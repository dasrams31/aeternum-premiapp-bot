"""
Aeternum PremiApp Bot - Wallet & Top Up Handlers
Terintegrasi langsung dengan Payment Gateway BAYAR GG untuk Top Up Saldo Instan.
"""

import base64
from datetime import datetime
import io
import logging
from typing import Optional
import qrcode
from aiogram import Bot, F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from database import crud
from bot.keyboards.user_kb import (
    NAV_DEPOSIT,
    back_to_main_kb,
    insufficient_balance_kb,
    invoice_kb,
    topup_presets_kb,
    wallet_menu_kb,
)
from bot.services.broadcast import notify_admin_checkout_attempt
from bot.services.fulfillment import deliver_purchased_product
from bot.services.group_guard import deny_group_private
from bot.services.qris import (
    find_available_unique_amount,
    generate_qr_input_file,
    make_dynamic_qris,
)
from webhook.gateway import get_payment_gateway

logger = logging.getLogger(__name__)
router = Router(name="wallet_router")


class TopUpState(StatesGroup):
    waiting_for_custom_amount = State()


def get_qr_buffered_file(
    gw_res: Optional[dict],
    fallback_payload: str,
    fallback_amount: int,
    filename: str = "topup_qris.png",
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


def generate_qr_image(payload: str) -> BufferedInputFile:
    """Generate gambar QR Code dari string QRIS dinamis."""
    return generate_qr_input_file(payload, filename="topup_qris.png")


@router.callback_query(F.data == "user_wallet")
async def cb_show_wallet(callback: CallbackQuery, session: AsyncSession) -> None:
    if await deny_group_private(callback):
        return
    user = callback.from_user
    db_user = await crud.get_user_by_id(session=session, user_id=user.id)
    balance = float(db_user.balance or 0.0) if db_user else 0.0
    ref_balance = float(db_user.referral_balance or 0.0) if db_user else 0.0

    fmt_bal = f"Rp {balance:,.0f}".replace(",", ".")
    fmt_ref = f"Rp {ref_balance:,.0f}".replace(",", ".")

    text = (
        f"💰 <b>DOMPET & SALDO PENGGUNA</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"💳 <b>Saldo Belanja Aktif:</b> <code>{fmt_bal}</code>\n"
        f"👥 <b>Saldo Komisi Afiliasi:</b> <code>{fmt_ref}</code>\n"
        f"<i>Saldo komisi dipakai otomatis sebagai diskon 10% di tiap pembelian produk.</i>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"<i>💡 Keuntungan isi saldo: Anda dapat langsung checkout produk dalam 1 detik tanpa perlu scan QRIS setiap kali transaksi!</i>"
    )

    if callback.message:
        await callback.message.edit_text(
            text=text,
            reply_markup=wallet_menu_kb(),
            parse_mode="HTML",
        )
    await callback.answer()


@router.message(StateFilter(None), F.text == NAV_DEPOSIT)
@router.callback_query(F.data == "wallet_topup")
async def cb_prompt_topup(event: Message | CallbackQuery) -> None:
    if await deny_group_private(event):
        return
    text = (
        "➕ <b>TOP UP SALDO VIA QRIS</b>\n\n"
        "Silakan pilih nominal saldo yang ingin Anda isi:"
    )
    if isinstance(event, CallbackQuery) and event.message:
        await event.message.edit_text(
            text=text,
            reply_markup=topup_presets_kb(),
            parse_mode="HTML",
        )
        await event.answer()
    elif isinstance(event, Message):
        await event.answer(
            text=text,
            reply_markup=topup_presets_kb(),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("topup_nom_"))
async def cb_topup_preset(callback: CallbackQuery, session: AsyncSession) -> None:
    if await deny_group_private(callback):
        return
    amount = float(callback.data.replace("topup_nom_", ""))
    await create_topup_invoice(callback=callback, session=session, amount=amount)


@router.callback_query(F.data == "topup_custom")
async def cb_topup_custom(callback: CallbackQuery, state: FSMContext) -> None:
    if await deny_group_private(callback):
        return
    await state.set_state(TopUpState.waiting_for_custom_amount)
    text = (
        "✏️ <b>NOMINAL TOP UP KUSTOM</b>\n\n"
        "Ketik nominal saldo yang ingin Anda isi (Minimal Rp 5.000):\n"
        "<i>(Contoh: 10000, 25000, 50000, 100000)</i>"
    )
    if callback.message:
        await callback.message.edit_text(
            text=text,
            reply_markup=back_to_main_kb(),
            parse_mode="HTML",
        )
    await callback.answer()


@router.message(TopUpState.waiting_for_custom_amount)
async def process_custom_amount(
    message: Message, state: FSMContext, session: AsyncSession
) -> None:
    try:
        amount = float(message.text.strip().replace(".", "").replace(",", ""))
        if amount < 5000:
            await message.answer("⚠️ Minimal top up adalah Rp 5.000 (ketentuan QRIS). Silakan ketik ulang:")
            return
    except ValueError:
        await message.answer("⚠️ Masukkan hanya angka tanpa titik/koma (Contoh: 10000):")
        return

    await state.clear()
    timestamp = datetime.utcnow().strftime("%Y%m%d%H%M")
    invoice_id = f"TOPUP-{timestamp}-{message.from_user.id % 10000:04d}"

    # Request Real QRIS ke Payment Gateway
    gateway = get_payment_gateway()
    from config import settings
    if (settings.PAYMENT_GATEWAY or "").lower() in ["gopay", "manual_gopay", ""]:
        amount = await find_available_unique_amount(session=session, base_amount=int(amount))

    customer_name = message.from_user.first_name if message.from_user else "Pembeli"
    gw_res = await gateway.create_qris_transaction(
        merchant_ref=invoice_id,
        amount=int(amount),
        customer_name=customer_name,
        description=f"Top Up Saldo #{invoice_id}",
    )

    qris_payload = ""
    gateway_ref = None
    qris_url = None

    if gw_res:
        qris_payload = gw_res.get("qris_string") or ""
        gateway_ref = gw_res.get("invoice_id")
        qris_url = gw_res.get("qris_url")
        if gw_res.get("amount"):
            amount = float(gw_res["amount"])

    if not qris_payload and not (gw_res and gw_res.get("qris_image")):
        qris_payload = make_dynamic_qris(amount=int(amount))

    trx = await crud.create_transaction(
        session=session,
        invoice_id=invoice_id,
        user_id=message.from_user.id,
        amount=amount,
        trx_type="TOPUP",
        qris_string=qris_payload,
        qris_image_url=qris_url,
        gateway_reference=gateway_ref,
    )

    # Notifikasi realtime ke admin: percobaan top-up (gateway OK maupun QR fallback).
    try:
        _buyer = message.from_user
        _buyer_label = _buyer.first_name or f"ID {_buyer.id}"
        if _buyer.username:
            _buyer_label = f"{_buyer.first_name or ''} (@{_buyer.username})".strip()
        await notify_admin_checkout_attempt(
            message.bot,
            invoice_id=invoice_id,
            product_label="Top Up Saldo",
            amount=amount,
            buyer_id=_buyer.id,
            buyer_label=_buyer_label,
            buyer_username=_buyer.username,
            gateway_ok=gateway_ref is not None,
        )
    except Exception:
        logger.exception(f"Gagal notifikasi checkout #{invoice_id} ke admin")

    fmt_amount = f"Rp {amount:,.0f}".replace(",", ".")
    caption = (
        f"🧾 <b>INVOICE TOP UP SALDO QRIS</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 <b>No. Invoice:</b> <code>{invoice_id}</code>\n"
        f"💵 <b>Nominal Transfer:</b> <code>{fmt_amount}</code>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"📌 <b>PETUNJUK:</b>\n"
        f"1. Scan kode QR di atas.\n"
        f"2. Transfer <b>TEPAT {fmt_amount}</b> (termasuk kode unik).\n"
        f"3. Saldo akan otomatis bertambah ke akun Anda dalam hitungan detik setelah pembayaran berhasil."
        f"4. Kalau saldo tidak bertambah otomatis, kirim bukti bayar lewat tombol <b>📤 Kirim Bukti Pembayaran</b> di bawah ini."
    )

    qr_file = get_qr_buffered_file(
        gw_res=gw_res,
        fallback_payload=qris_payload,
        fallback_amount=int(amount),
        filename="topup_qris.png",
    )
    sent_msg = await message.answer_photo(
        photo=qr_file,
        caption=caption,
        reply_markup=invoice_kb(invoice_id),
        parse_mode="HTML",
    )
    await crud.update_transaction_message_id(
        session=session,
        transaction_id=invoice_id,
        message_id=sent_msg.message_id,
    )


async def create_topup_invoice(callback: CallbackQuery, session: AsyncSession, amount: float) -> None:
    user = callback.from_user
    timestamp = datetime.utcnow().strftime("%Y%m%d%H%M")
    invoice_id = f"TOPUP-{timestamp}-{user.id % 10000:04d}"

    gateway = get_payment_gateway()
    from config import settings
    if (settings.PAYMENT_GATEWAY or "").lower() in ["gopay", "manual_gopay", ""]:
        amount = await find_available_unique_amount(session=session, base_amount=int(amount))

    gw_res = await gateway.create_qris_transaction(
        merchant_ref=invoice_id,
        amount=int(amount),
        customer_name=user.first_name or "Pembeli",
        description=f"Top Up Saldo #{invoice_id}",
    )

    qris_payload = ""
    gateway_ref = None
    qris_url = None

    if gw_res:
        qris_payload = gw_res.get("qris_string") or ""
        gateway_ref = gw_res.get("invoice_id")
        qris_url = gw_res.get("qris_url")
        if gw_res.get("amount"):
            amount = float(gw_res["amount"])

    if not qris_payload and not (gw_res and gw_res.get("qris_image")):
        qris_payload = make_dynamic_qris(amount=int(amount))

    trx = await crud.create_transaction(
        session=session,
        invoice_id=invoice_id,
        user_id=user.id,
        amount=amount,
        trx_type="TOPUP",
        qris_string=qris_payload,
        qris_image_url=qris_url,
        gateway_reference=gateway_ref,
    )

    # Notifikasi realtime ke admin: percobaan top-up (gateway OK maupun QR fallback).
    try:
        _buyer_label = user.first_name or f"ID {user.id}"
        if user.username:
            _buyer_label = f"{user.first_name or ''} (@{user.username})".strip()
        await notify_admin_checkout_attempt(
            callback.bot,
            invoice_id=invoice_id,
            product_label="Top Up Saldo",
            amount=amount,
            buyer_id=user.id,
            buyer_label=_buyer_label,
            buyer_username=user.username,
            gateway_ok=gateway_ref is not None,
        )
    except Exception:
        logger.exception(f"Gagal notifikasi checkout #{invoice_id} ke admin")

    fmt_amount = f"Rp {amount:,.0f}".replace(",", ".")
    caption = (
        f"🧾 <b>INVOICE TOP UP SALDO QRIS</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 <b>No. Invoice:</b> <code>{invoice_id}</code>\n"
        f"💵 <b>Nominal Transfer:</b> <code>{fmt_amount}</code>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"📌 <b>PETUNJUK:</b>\n"
        f"1. Scan kode QR di atas.\n"
        f"2. Transfer <b>TEPAT {fmt_amount}</b> (termasuk kode unik).\n"
        f"3. Saldo akan otomatis bertambah ke akun Anda dalam hitungan detik setelah pembayaran berhasil."
        f"4. Kalau saldo tidak bertambah otomatis, kirim bukti bayar lewat tombol <b>📤 Kirim Bukti Pembayaran</b> di bawah ini."
    )

    qr_file = get_qr_buffered_file(
        gw_res=gw_res,
        fallback_payload=qris_payload,
        fallback_amount=int(amount),
        filename="topup_qris.png",
    )
    if callback.message:
        await callback.message.delete()
        sent_msg = await callback.message.answer_photo(
            photo=qr_file,
            caption=caption,
            reply_markup=invoice_kb(invoice_id),
            parse_mode="HTML",
        )
        await crud.update_transaction_message_id(
            session=session,
            transaction_id=invoice_id,
            message_id=sent_msg.message_id,
        )
    await callback.answer()


# ==========================================
# BAYAR PAKAI SALDO INTERNAL (INSTAN 1 DETIK)
# ==========================================
@router.callback_query(F.data.startswith("pay_balance_"))
async def cb_pay_with_balance(
    callback: CallbackQuery, session: AsyncSession, bot: Bot, state: FSMContext
) -> None:
    user = callback.from_user
    product_id = int(callback.data.replace("pay_balance_", ""))

    # Guard checkout-ke-DM (aturan terkunci 25 Nov 2026): bayar pakai saldo
    # juga HANYA di DM bot, sama seperti Beli via QRIS. Keyboard lama di
    # grup ditolak di sini supaya transaksi tidak pernah dibuat dari grup.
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

    # Ambil promo jika ada di state
    state_data = await state.get_data()
    promo_code = state_data.get("applied_promo_code")
    discount_amount = state_data.get("applied_discount", 0.0)
    unit_price = state_data.get("final_price", float(product.price))
    unit_price = float(unit_price or float(product.price))

    # Jumlah pembelian (1-10) dari stepper detail produk. Validasi ulang
    # server-side sebelum saldo dipotong.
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
    # dihitung dari TOTAL. qty=1 hasilnya identik lama.
    total_unit_price = unit_price * quantity
    total_discount = float(discount_amount or 0.0) * quantity
    total_original = float(product.price) * quantity

    db_user = await crud.get_user_by_id(session=session, user_id=user.id)
    current_balance = float(db_user.balance or 0.0) if db_user else 0.0

    # Diskon saldo komisi: 10% dari harga setelah voucher, dibayar dari
    # saldo komisi pembeli (dipotong saat pembayaran berhasil).
    ref_balance = float(db_user.referral_balance or 0.0) if db_user else 0.0
    referral_discount = crud.compute_referral_discount(ref_balance, total_unit_price)
    final_amount = total_unit_price - referral_discount

    # JIKA SALDO KURANG: Tampilkan layar bantuan topup / bayar QRIS
    if current_balance < final_amount:
        fmt_bal = f"Rp {current_balance:,.0f}".replace(",", ".")
        fmt_price = f"Rp {final_amount:,.0f}".replace(",", ".")
        fmt_shortage = f"Rp {final_amount - current_balance:,.0f}".replace(",", ".")

        text_insufficient = (
            f"⚠️ <b>SALDO BELANJA TIDAK MENCUKUPI</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"📦 <b>Produk:</b> {product.name}"
            f"{f' × {quantity}' if quantity > 1 else ''}\n"
            f"💵 <b>Total Tagihan:</b> <code>{fmt_price}</code>\n"
            f"💳 <b>Saldo Anda:</b> <code>{fmt_bal}</code>\n"
            f"🔴 <b>Kekurangan:</b> <code>{fmt_shortage}</code>\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"Silakan <b>Top Up Saldo</b> terlebih dahulu atau langsung bayar via <b>QRIS</b> di bawah ini:"
        )

        if callback.message:
            await callback.message.edit_text(
                text=text_insufficient,
                reply_markup=insufficient_balance_kb(product_id),
                parse_mode="HTML",
            )
        await callback.answer("Saldo tidak mencukupi!", show_alert=False)
        return

    # JIKA SALDO CUKUP: Potong saldo secara atomic
    deducted = await crud.deduct_user_balance_atomic(
        session=session, user_id=user.id, amount=final_amount
    )

    if not deducted:
        await callback.answer("Gagal memotong saldo. Silakan coba kembali!", show_alert=True)
        return

    await state.clear()
    timestamp = datetime.utcnow().strftime("%Y%m%d%H%M")
    invoice_id = f"BAL-{timestamp}-{user.id % 10000:04d}"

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
        trx_type="PURCHASE",
        payment_method="BALANCE",
        quantity=quantity,
    )

    # Saldo sudah dipotong di atas: tandai LUNAS DULU sebelum deliver,
    # supaya bila pengiriman gagal transaksi tetap tercatat PAID (bukan
    # PENDING) dan percobaan ulang tidak memfinalisasi stok baru.
    trx = await crud.mark_transaction_paid(
        session=session, transaction_id=trx.id
    ) or trx

    # Kirim produk instan ke pembeli
    await deliver_purchased_product(
        bot=bot, session=session, transaction=trx, product=product
    )

    if callback.message:
        await callback.message.delete()

    if referral_discount > 0:
        await callback.answer(
            f"Pembayaran berhasil! Diskon saldo komisi Rp {referral_discount:,.0f} dipakai.".replace(",", "."),
            show_alert=True,
        )
    else:
        await callback.answer("Pembayaran berhasil dipotong dari saldo!", show_alert=True)
