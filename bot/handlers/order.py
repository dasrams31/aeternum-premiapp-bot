"""
Aeternum PremiApp Bot - Order & QRIS Payment Handlers
Terintegrasi langsung dengan Payment Gateway BAYAR GG (QRIS Dinamis API).
"""

import base64
from datetime import datetime, timedelta, timezone
import io
import logging
from typing import Optional
import qrcode
from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from database import crud
from bot.keyboards.user_kb import (
    back_to_main_kb,
    contact_admin_kb,
    delivery_kb,
    invoice_kb,
)
from bot.services.broadcast import notify_admin_checkout_attempt
from bot.services.fulfillment import deliver_purchased_product, split_delivered_items
from bot.services.qris import (
    find_available_unique_amount,
    generate_qr_input_file,
    make_dynamic_qris,
)
from webhook.gateway import get_payment_gateway

logger = logging.getLogger(__name__)
router = Router(name="order_router")


def get_qr_buffered_file(
    gw_res: Optional[dict],
    fallback_payload: str,
    fallback_amount: int,
    filename: str = "qris_payment.png",
) -> BufferedInputFile:
    if gw_res:
        qris_image_b64 = gw_res.get("qris_image")
        if qris_image_b64:
            if "," in qris_image_b64:
                qris_image_b64 = qris_image_b64.split(",", 1)[1]
            try:
                img_bytes = base64.b64decode(qris_image_b64)
                return BufferedInputFile(img_bytes, filename=filename)
            except Exception as e:
                logger.warning(f"Gagal decode base64 QR: {e}")
        qris_string = gw_res.get("qris_string")
        if qris_string:
            return generate_qr_input_file(qris_string, filename=filename)

    payload = fallback_payload or make_dynamic_qris(amount=int(fallback_amount))
    return generate_qr_input_file(payload, filename=filename, amount=int(fallback_amount))


@router.callback_query(F.data.startswith("buy_"))
async def cb_create_order(
    callback: CallbackQuery, session: AsyncSession, state: FSMContext
) -> None:
    user = callback.from_user
    product_id = int(callback.data.split("_")[1])

    # Guard checkout-ke-DM (aturan terkunci 25 Nov 2026): checkout HANYA
    # di DM bot. Keyboard lama yang masih menampilkan tombol Beli callback
    # di grup ditolak di sini supaya invoice tidak pernah terbit di grup.
    if callback.message and callback.message.chat.type in ("group", "supergroup"):
        await callback.answer(
            "Checkout hanya bisa lewat DM bot. Ketuk tombol Checkout di DM Bot untuk lanjut.",
            show_alert=True,
        )
        return

    product = await crud.get_product_by_id(session=session, product_id=product_id)

    if not product or not product.is_active:
        await callback.answer("Produk tidak tersedia!", show_alert=True)
        return

    if getattr(product, "is_out_of_stock", False):
        await callback.answer("Stok produk ini belum tersedia!", show_alert=True)
        return

    state_data = await state.get_data()
    promo_code = state_data.get("applied_promo_code")
    discount_amount = state_data.get("applied_discount", 0.0)
    unit_price = state_data.get("final_price", float(product.price))
    unit_price = float(unit_price or float(product.price))

    # Jumlah pembelian (1-10) dari stepper detail produk. Validasi ulang
    # server-side: jangan percaya angka di callback data.
    max_quantity = await crud.max_order_quantity(session=session, product=product)
    quantity = int(state_data.get(f"qty_{product.id}", 1) or 1)
    if product.product_type == "TEXT_STOCK":
        available_stock = await crud.count_available_stock(
            session=session, product_id=product.id
        )
        if available_stock < 1:
            await callback.answer(
                "Mohon maaf, stok produk ini baru saja habis!",
                show_alert=True,
            )
            return
        if available_stock < quantity:
            await callback.answer(
                f"Stok produk ini tinggal {available_stock}, kurangi jumlah pembelian!",
                show_alert=True,
            )
            return
    quantity = max(1, min(quantity, max(1, max_quantity)))

    # Total = qty x harga satuan setelah voucher; diskon referral 10%
    # dihitung dari TOTAL (bukan satuan). qty=1 hasilnya identik lama.
    total_unit_price = unit_price * quantity
    total_discount = float(discount_amount or 0.0) * quantity
    total_original = float(product.price) * quantity
    # Diskon saldo komisi: 10% dari harga setelah voucher, dibayar dari
    # saldo komisi pembeli (dipotong saat pembayaran berhasil).
    db_user = await crud.get_user_by_id(session=session, user_id=user.id)
    ref_balance = float(db_user.referral_balance or 0.0) if db_user else 0.0
    referral_discount = crud.compute_referral_discount(ref_balance, total_unit_price)
    final_amount = total_unit_price - referral_discount
    await state.clear()

    timestamp = datetime.utcnow().strftime("%Y%m%d%H%M")
    invoice_id = f"AP-{timestamp}-{user.id % 10000:04d}"

    # 1. KUNCI STOK SEMENTARA (15 MENIT)
    if product.product_type == "TEXT_STOCK":
        reserved_items = await crud.reserve_stock_items_atomic(
            session=session,
            product_id=product.id,
            transaction_id=invoice_id,
            quantity=quantity,
            duration_minutes=15,
        )
        if not reserved_items:
            await callback.answer(
                "Mohon maaf, stok produk ini baru saja habis atau sedang dalam proses pembayaran pembeli lain!",
                show_alert=True,
            )
            return

    # 2. REQUEST QRIS DINAMIS KE PAYMENT GATEWAY
    gateway = get_payment_gateway()
    if (settings.PAYMENT_GATEWAY or "").lower() in ["gopay", "manual_gopay", ""]:
        # Terapkan kode unik agar mutasi dapat dicocokkan otomatis
        final_amount = await find_available_unique_amount(session=session, base_amount=int(final_amount))

    gw_res = await gateway.create_qris_transaction(
        merchant_ref=invoice_id,
        amount=int(final_amount),
        customer_name=user.first_name or "Pembeli",
        description=f"Order #{invoice_id} - {product.name}",
    )

    qris_payload = ""
    gateway_ref = None
    pay_url = None
    qris_url = None

    if gw_res:
        qris_payload = gw_res.get("qris_string") or ""
        gateway_ref = gw_res.get("invoice_id")
        pay_url = gw_res.get("payment_url")
        qris_url = gw_res.get("qris_url")
        if gw_res.get("amount"):
            final_amount = float(gw_res["amount"])

    # Fallback string jika gateway offline
    if not qris_payload and not (gw_res and gw_res.get("qris_image")):
        qris_payload = make_dynamic_qris(amount=int(final_amount))

    # Simpan transaksi ke database
    trx = await crud.create_transaction(
        session=session,
        invoice_id=invoice_id,
        user_id=user.id,
        product_id=product.id,
        amount=final_amount,
        original_amount=total_original,
        discount_amount=total_discount,
        referral_discount=referral_discount,
        promo_code=promo_code,
        qris_string=qris_payload,
        qris_image_url=qris_url,
        gateway_reference=gateway_ref,
        quantity=quantity,
    )

    # Notifikasi realtime ke admin: tiap percobaan checkout dilaporkan
    # langsung (gateway OK maupun QR fallback) supaya admin bisa follow-up.
    try:
        _buyer_label = user.first_name or f"ID {user.id}"
        if user.username:
            _buyer_label = f"{user.first_name or ''} (@{user.username})".strip()
        await notify_admin_checkout_attempt(
            callback.bot,
            invoice_id=invoice_id,
            product_label=product.name,
            amount=final_amount,
            buyer_id=user.id,
            buyer_label=_buyer_label,
            buyer_username=user.username,
            gateway_ok=gateway_ref is not None,
            quantity=quantity,
        )
    except Exception:
        logger.exception(f"Gagal notifikasi checkout #{invoice_id} ke admin")

    formatted_price = f"Rp {final_amount:,.0f}".replace(",", ".")
    discount_info = f"\n✂️ <b>Diskon Promo ({promo_code}):</b> -Rp {total_discount:,.0f}".replace(",", ".") if promo_code else ""
    ref_info = f"\n💰 <b>Diskon Saldo Komisi (10%):</b> -Rp {referral_discount:,.0f}".replace(",", ".") if referral_discount > 0 else ""
    # Baris jumlah hanya bila qty > 1; qty=1 caption identik lama.
    if quantity > 1:
        qty_line = f"🔢 <b>Jumlah:</b> {quantity}x @ Rp {unit_price:,.0f}".replace(",", ".")
        product_line = f"📦 <b>Produk:</b> {product.name} × {quantity}\n{qty_line}\n"
    else:
        product_line = f"📦 <b>Produk:</b> {product.name}\n"

    caption_text = (
        f"🧾 <b>INVOICE PEMBAYARAN QRIS RESMI</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 <b>No. Invoice:</b> <code>{invoice_id}</code>\n"
        f"{product_line}"
        f"💰 <b>Harga Normal:</b> Rp {total_original:,.0f}".replace(",", ".") + f"{discount_info}{ref_info}\n"
        f"💵 <b>Total Tagihan:</b> <code>{formatted_price}</code>\n"
        f"🔒 <b>Stok:</b> <i>Diamankan untuk pesanan ini</i>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"📌 <b>PETUNJUK PEMBAYARAN:</b>\n"
        f"1. Scan kode QR di atas menggunakan GoPay / OVO / DANA / BCA / Livin / ShopeePay.\n"
        f"2. Pastikan nominal transfer <b>TEPAT {formatted_price}</b> (termasuk kode unik).\n"
        f"3. Pembayaran akan terkonfirmasi secara <b>OTOMATIS</b> dalam hitungan detik.\n"
        f"4. Atau tekan tombol <b>🔄 Cek Status Pembayaran</b> di bawah ini.\n"
        f"5. Kalau pembayaran tidak terkonfirmasi otomatis, kirim bukti bayar lewat tombol <b>📤 Kirim Bukti Pembayaran</b> di bawah ini.\n"
    )

    qr_file = get_qr_buffered_file(
        gw_res=gw_res,
        fallback_payload=qris_payload,
        fallback_amount=int(final_amount),
        filename="qris_payment.png",
    )

    if callback.message:
        await callback.message.delete()
        sent_msg = await callback.message.answer_photo(
            photo=qr_file,
            caption=caption_text,
            reply_markup=invoice_kb(invoice_id),
            parse_mode="HTML",
        )
        await crud.update_transaction_message_id(
            session=session,
            transaction_id=invoice_id,
            message_id=sent_msg.message_id,
        )
    await callback.answer()


@router.callback_query(F.data.startswith("check_trx_"))
async def cb_check_transaction(
    callback: CallbackQuery, session: AsyncSession, bot: Bot
) -> None:
    invoice_id = callback.data.replace("check_trx_", "")
    trx = await crud.get_transaction_by_id(session=session, transaction_id=invoice_id)

    if not trx:
        await callback.answer("Invoice tidak ditemukan!", show_alert=True)
        return

    if trx.status == "PAID":
        await callback.answer("✅ Pembayaran sudah terkonfirmasi lunas!", show_alert=True)
        return

    if trx.status == "REJECTED":
        # Ditolak admin secara manual: tetap diam soal penolakan, jawab
        # sama seperti pembayaran belum terdeteksi supaya pembeli tidak
        # diberi info apa pun tentang keputusan admin.
        await callback.answer(
            "⏳ Pembayaran belum terdeteksi. Silakan selesaikan transfer lalu coba kembali dalam beberapa detik.",
            show_alert=True,
        )
        return

    # Cek status live ke server Payment Gateway (BAYAR GG)
    gateway = get_payment_gateway()
    check_ref = trx.gateway_reference or trx.id
    status_data = await gateway.check_payment_status(check_ref)

    if status_data and status_data.get("status") in ["paid", "PAID", "SETTLEMENT"]:
        # Pembayaran telah lunas di gateway! Eksekusi pengiriman instan
        product = await crud.get_product_by_id(session=session, product_id=trx.product_id)
        if product:
            # Tandai LUNAS DULU sebelum deliver: bila pengiriman gagal
            # (DM pembeli tidak bisa dikirim), transaksi tetap tercatat
            # PAID dan ketukan tombol berikutnya tidak memfinalisasi
            # stok baru untuk invoice yang sama.
            trx = await crud.mark_transaction_paid(
                session=session, transaction_id=trx.id
            ) or trx
            await deliver_purchased_product(
                bot=bot, session=session, transaction=trx, product=product
            )
            if callback.message:
                await callback.message.delete()
            await callback.answer("🎉 Pembayaran Anda berhasil dikonfirmasi!", show_alert=True)
            return

    await callback.answer(
        "⏳ Pembayaran belum terdeteksi. Silakan selesaikan transfer lalu coba kembali dalam beberapa detik.",
        show_alert=True,
    )


@router.callback_query(F.data.startswith("confirm_admin_"))
async def cb_confirm_admin(
    callback: CallbackQuery, session: AsyncSession, bot: Bot
) -> None:
    """Tombol 'Sudah terima' di pesan pengiriman (semua tipe produk).

    Pembeli mengetuk tombol ini setelah menerima produk -> admin menerima
    notifikasi DM berisi identitas pembeli + produk + invoice. Tombol URL
    'Hubungi Admin' tidak bisa melaporkan kliknya, jadi konfirmasi harus
    lewat callback di dalam bot. Sekali ketuk per invoice (kolom
    admin_confirmed_at); ketukan berikutnya dijawab tanpa notifikasi baru,
    dan tombol konfirmasi dihapus dari pesan pembeli.
    """
    invoice_id = callback.data.replace("confirm_admin_", "", 1)
    trx = await crud.get_transaction_by_id(session=session, transaction_id=invoice_id)

    if not trx:
        await callback.answer("Invoice tidak ditemukan!", show_alert=True)
        return

    if callback.from_user.id != trx.user_id:
        await callback.answer("Tombol ini hanya untuk pembeli pesanan ini.", show_alert=True)
        return

    if trx.status != "PAID":
        await callback.answer("Pesanan ini belum lunas.", show_alert=True)
        return

    if getattr(trx, "admin_confirmed_at", None):
        await callback.answer("Sudah dikonfirmasi sebelumnya.", show_alert=True)
        if callback.message:
            try:
                await callback.message.edit_reply_markup(
                    reply_markup=delivery_kb(
                        invoice_id,
                        confirmed=True,
                        copy_items=split_delivered_items(trx.delivered_content),
                    )
                )
            except Exception:
                pass
        return

    product = await crud.get_product_by_id(session=session, product_id=trx.product_id)
    buyer = await crud.get_user_by_id(session=session, user_id=trx.user_id)

    trx.admin_confirmed_at = datetime.now(timezone.utc)
    await session.commit()

    buyer_label = f"ID {trx.user_id}"
    if buyer:
        if buyer.username:
            buyer_label = f"{buyer.first_name or ''} (@{buyer.username})".strip()
        elif buyer.first_name:
            buyer_label = buyer.first_name
    price_str = f"Rp {float(trx.amount or 0):,.0f}".replace(",", ".")
    wib_now = (datetime.utcnow() + timedelta(hours=7)).strftime("%d %b %Y %H:%M WIB")
    admin_text = (
        f"💬 <b>KONFIRMASI PEMBELI</b>\n\n"
        f"📦 <b>Produk:</b> {product.name if product else '-'}\n"
        f"👤 <b>Pembeli:</b> {buyer_label}\n"
        f"🆔 <b>ID:</b> <code>{trx.user_id}</code>\n"
        f"💰 <b>Harga:</b> {price_str}\n"
        f"🧾 <b>Invoice:</b> <code>{trx.id}</code>\n"
        f"🕐 <b>Waktu konfirmasi:</b> {wib_now}\n\n"
        f"<i>Pembeli menekan tombol Konfirmasi ke Admin. Balas lewat tombol chat di bawah.</i>"
    )
    # Tombol chat SELALU ada: thread order-chat (chat_seller_) jalan untuk
    # admin tanpa peduli pembeli punya username atau tidak. Bila pembeli
    # punya username, tambah juga tombol langsung ke DM Telegram-nya.
    rows = [
        [
            InlineKeyboardButton(
                text="💬 Balas via Chat Bot",
                callback_data=f"chat_seller_{trx.id}",
            )
        ]
    ]
    if buyer and buyer.username:
        rows.append(
            [
                InlineKeyboardButton(
                    text="📱 Chat Pembeli (Telegram)",
                    url=f"https://t.me/{buyer.username}",
                )
            ]
        )
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    try:
        await bot.send_message(
            chat_id=settings.ADMIN_ID,
            text=admin_text,
            parse_mode="HTML",
            reply_markup=markup,
        )
    except Exception:
        logger.exception(f"Gagal mengirim konfirmasi pembelian #{trx.id} ke admin")

    if callback.message:
        try:
            await callback.message.edit_reply_markup(
                reply_markup=delivery_kb(
                    invoice_id,
                    confirmed=True,
                    copy_items=split_delivered_items(trx.delivered_content),
                )
            )
        except Exception:
            pass
    await callback.answer("✅ Konfirmasi terkirim ke admin. Silakan chat admin via tombol Chat penjual atau Hubungi Admin.")


REPORT_ISSUE_COOLDOWN = timedelta(minutes=10)


@router.callback_query(F.data.startswith("report_issue_"))
async def cb_report_issue(
    callback: CallbackQuery, session: AsyncSession, bot: Bot
) -> None:
    """Tombol 'Ada Kendala? Beri Tahu Admin' di pesan invoice (bayar/top-up).

    Pembeli yang pembayarannya macet/gagal mengetuk tombol ini -> admin
    menerima notifikasi DM berisi identitas pembeli + invoice + produk, jadi
    admin tahu siapa yang butuh bantuan tanpa menunggu chat masuk. Satu
    laporan per 10 menit per invoice (kolom issue_reported_at) supaya admin
    tidak kebanjiran ketukan berulang.
    """
    invoice_id = callback.data.replace("report_issue_", "", 1)
    trx = await crud.get_transaction_by_id(session=session, transaction_id=invoice_id)

    if not trx:
        await callback.answer("Invoice tidak ditemukan!", show_alert=True)
        return

    if callback.from_user.id != trx.user_id:
        await callback.answer("Tombol ini hanya untuk pemilik pesanan ini.", show_alert=True)
        return

    last_report = getattr(trx, "issue_reported_at", None)
    if last_report:
        # WAJIB aware-UTC: Postgres server ini menafsir datetime naive
        # sebagai Asia/Shanghai, jadi nilai naive tersimpan 8 jam lebih awal
        # dan perbandingan cooldown jadi salah (tes: laporan kedua lolos).
        # Kolom ini selalu ditulis aware (lihat di bawah) dan dibandingkan
        # dengan jam aware, jadi selisihnya benar.
        if last_report.tzinfo is None:
            last_report = last_report.replace(tzinfo=timezone.utc)
        elapsed = datetime.now(timezone.utc) - last_report
        if elapsed < REPORT_ISSUE_COOLDOWN:
            await callback.answer(
                "Laporanmu sudah dikirim ke admin. Tunggu sebentar ya, admin akan segera merespons.",
                show_alert=True,
            )
            return

    product = None
    if trx.product_id:
        product = await crud.get_product_by_id(session=session, product_id=trx.product_id)
    buyer = await crud.get_user_by_id(session=session, user_id=trx.user_id)

    trx.issue_reported_at = datetime.now(timezone.utc)
    await session.commit()

    product_name = product.name if product else "Top Up Saldo"
    buyer_label = f"ID {trx.user_id}"
    if buyer:
        if buyer.username:
            buyer_label = f"{buyer.first_name or ''} (@{buyer.username})".strip()
        elif buyer.first_name:
            buyer_label = buyer.first_name
    price_str = f"Rp {float(trx.amount or 0):,.0f}".replace(",", ".")
    wib_now = (datetime.utcnow() + timedelta(hours=7)).strftime("%d %b %Y %H:%M WIB")
    admin_text = (
        f"⚠️ <b>BUTUH BANTUAN</b>\n\n"
        f"📦 <b>Produk:</b> {product_name}\n"
        f"👤 <b>Pembeli:</b> {buyer_label}\n"
        f"🆔 <b>ID:</b> <code>{trx.user_id}</code>\n"
        f"💰 <b>Nominal:</b> {price_str}\n"
        f"🧾 <b>Invoice:</b> <code>{trx.id}</code>\n"
        f"📌 <b>Status:</b> {trx.status}\n"
        f"🕐 <b>Waktu laporan:</b> {wib_now}\n\n"
        f"<i>Pembeli menekan 'Ada Kendala? Beri Tahu Admin' dari pesan invoice. Balas lewat tombol chat di bawah.</i>"
    )
    # Tombol chat SELALU ada: thread order-chat (chat_seller_) jalan untuk
    # admin tanpa peduli pembeli punya username atau tidak. Bila pembeli
    # punya username, tambah juga tombol langsung ke DM Telegram-nya.
    rows = [
        [
            InlineKeyboardButton(
                text="💬 Balas via Chat Bot",
                callback_data=f"chat_seller_{trx.id}",
            )
        ]
    ]
    if buyer and buyer.username:
        rows.append(
            [
                InlineKeyboardButton(
                    text="📱 Chat Pembeli (Telegram)",
                    url=f"https://t.me/{buyer.username}",
                )
            ]
        )
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    try:
        await bot.send_message(
            chat_id=settings.ADMIN_ID,
            text=admin_text,
            parse_mode="HTML",
            reply_markup=markup,
        )
    except Exception:
        logger.exception(f"Gagal mengirim laporan kendala #{trx.id} ke admin")

    await callback.answer("✅ Admin sudah diberitahu. Silakan lanjut chat admin via tombol Hubungi Admin.")


@router.callback_query(F.data.startswith("cancel_trx_"))
async def cb_cancel_transaction(
    callback: CallbackQuery, session: AsyncSession
) -> None:
    invoice_id = callback.data.replace("cancel_trx_", "")
    trx = await crud.get_transaction_by_id(session=session, transaction_id=invoice_id)

    if trx and trx.status == "PENDING":
        trx.status = "CANCELLED"
        await session.commit()
        await crud.release_reserved_stock(session=session, transaction_id=invoice_id)

    text = (
        f"❌ <b>PESANAN DIBATALKAN</b>\n\n"
        f"Invoice <code>{invoice_id}</code> telah berhasil dibatalkan.\n"
        f"Stok produk telah dikembalikan ke sistem. Anda dapat membuat pesanan baru kapan saja."
    )

    if callback.message:
        if callback.message.photo:
            await callback.message.delete()
            await callback.message.answer(
                text=text,
                reply_markup=back_to_main_kb(),
                parse_mode="HTML",
            )
        else:
            await callback.message.edit_text(
                text=text,
                reply_markup=back_to_main_kb(),
                parse_mode="HTML",
            )
    await callback.answer("Pesanan dibatalkan & stok dikembalikan.")
