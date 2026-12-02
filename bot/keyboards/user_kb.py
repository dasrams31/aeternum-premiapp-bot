"""
Aeternum PremiApp Bot - Keyboard Antarmuka Pengguna (User UI & MiniApp)
"""

import logging
from typing import List, Optional
from aiogram.types import (
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    WebAppInfo,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder

from config import settings
from database.models import Category, Product, Transaction

logger = logging.getLogger(__name__)

# Deep-link checkout ke DM bot. Cerminan BOT_DEEP_LINK_BASE di
# bot/services/broadcast.py (username bot tidak pernah berubah).
# Dipakai saat detail produk dibuka di grup: tombol bayar di grup HARUS
# berupa URL ke DM, bukan callback, supaya invoice tidak pernah terbit
# di grup. Aturan terkunci 25 Nov 2026 (perintah user).
BOT_DEEP_LINK_BASE = "https://t.me/aeternum_premibot"


# Label tombol keyboard navigasi persisten (ReplyKeyboardMarkup).
# Satu sumber kebenaran: dipakai main_reply_kb() dan filter F.text handler.
NAV_CATALOG = "🛍️ Katalog Produk"
NAV_DEPOSIT = "💰 Deposit"
NAV_VOUCHER = "🎟️ Voucher"
NAV_HISTORY = "📜 Riwayat Pesanan"
NAV_HOW_TO_BUY = "💎 Cara Pembelian"
NAV_INFO = "ℹ️ Informasi"
NAV_REFERRAL = "👥 Afiliasi"
NAV_HELP = "💬 Bantuan / CS"
NAV_WEBSTORE = "🚀 Web Store Aeternum"
NAV_ADMIN = "⚙️ Panel Admin Toko"

NAV_INTRO_TEXT = (
    "🧭 <b>NAVIGASI CEPAT</b>\n\n"
    "Tombol di bawah kolom chat selalu tersedia. Ketuk untuk berpindah menu tanpa mengetik perintah."
)


def get_miniapp_url() -> Optional[str]:
    """Mendapatkan URL WebApp jika menggunakan protokol HTTPS valid."""
    base_url = (settings.WEBHOOK_HOST or "").strip()
    if base_url.startswith("https://"):
        return f"{base_url.rstrip('/')}/app"
    return "https://store.peka.ai.id"


def main_menu_kb(is_admin: bool = False) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    
    # Tombol Web Store Aeternum Shop
    builder.row(
        InlineKeyboardButton(
            text="🚀 Buka Web Store Aeternum",
            url="https://store.peka.ai.id"
        )
    )
    
    builder.row(
        InlineKeyboardButton(text="🛍️ Katalog Produk", callback_data="user_catalog"),
        InlineKeyboardButton(text="💰 Dompet & Saldo", callback_data="user_wallet"),
    )
    builder.row(
        InlineKeyboardButton(text="👥 Program Afiliasi", callback_data="user_referral"),
        InlineKeyboardButton(text="📜 Riwayat Pesanan", callback_data="user_history"),
    )
    builder.row(
        InlineKeyboardButton(text="💎 Cara Pembelian", callback_data="user_how_to_buy"),
        InlineKeyboardButton(text="💬 Bantuan / CS", callback_data="user_help"),
    )
    if is_admin:
        builder.row(
            InlineKeyboardButton(text="⚙️ Panel Admin Toko", callback_data="admin_dashboard")
        )
    return builder.as_markup()


def main_reply_kb(is_admin: bool = False) -> ReplyKeyboardMarkup:
    """Keyboard navigasi persisten di bawah kolom chat (ReplyKeyboardMarkup).

    Tombol mengirim labelnya sebagai pesan teks; tiap label ditangani handler
    pesan dengan StateFilter(None) supaya tidak mengganggu alur FSM yang
    sedang berjalan (kode promo, klaim garansi, nominal top-up, dll).
    Reply keyboard Telegram tidak bisa membawa tombol URL, jadi Web Store
    dibuka lewat pesan berisi tombol inline URL.
    """
    builder = ReplyKeyboardBuilder()
    builder.row(
        KeyboardButton(text=NAV_CATALOG),
        KeyboardButton(text=NAV_DEPOSIT),
    )
    builder.row(
        KeyboardButton(text=NAV_VOUCHER),
        KeyboardButton(text=NAV_HISTORY),
    )
    builder.row(
        KeyboardButton(text=NAV_HOW_TO_BUY),
        KeyboardButton(text=NAV_INFO),
    )
    builder.row(
        KeyboardButton(text=NAV_REFERRAL),
        KeyboardButton(text=NAV_HELP),
    )
    builder.row(
        KeyboardButton(text=NAV_WEBSTORE),
    )
    if is_admin:
        builder.row(
            KeyboardButton(text=NAV_ADMIN),
        )
    return builder.as_markup(
        resize_keyboard=True,
        input_field_placeholder="Pilih menu...",
    )


def webstore_kb() -> InlineKeyboardMarkup:
    """Tombol inline URL ke Web Store (balasan tombol navigasi Web Store)."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="🚀 Buka Web Store Aeternum",
            url="https://store.peka.ai.id",
        )
    )
    return builder.as_markup()


def wallet_menu_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="➕ Top Up Saldo via QRIS", callback_data="wallet_topup")
    )
    builder.row(
        InlineKeyboardButton(text="🛍️ Belanja dari Katalog", callback_data="user_catalog"),
        InlineKeyboardButton(text="🏠 Menu Utama", callback_data="back_to_main"),
    )
    return builder.as_markup()


def topup_presets_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="Rp 10.000", callback_data="topup_nom_10000"),
        InlineKeyboardButton(text="Rp 25.000", callback_data="topup_nom_25000"),
    )
    builder.row(
        InlineKeyboardButton(text="Rp 50.000", callback_data="topup_nom_50000"),
        InlineKeyboardButton(text="Rp 100.000", callback_data="topup_nom_100000"),
    )
    builder.row(
        InlineKeyboardButton(text="✏️ Nominal Kustom", callback_data="topup_custom"),
        InlineKeyboardButton(text="❌ Batalkan", callback_data="user_wallet"),
    )
    return builder.as_markup()


def categories_kb(categories: List[Category]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for cat in categories:
        builder.row(
            InlineKeyboardButton(text=f"📂 {cat.name}", callback_data=f"cat_{cat.id}")
        )
    builder.row(
        InlineKeyboardButton(text="🔙 Kembali ke Menu Utama", callback_data="back_to_main")
    )
    return builder.as_markup()


def products_kb(products_with_stock: List[tuple[Product, int]]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for prod, stock_count in products_with_stock:
        if getattr(prod, "is_out_of_stock", False):
            stock_badge = "🔴 Stok Belum Tersedia"
        elif prod.product_type == "TEXT_STOCK":
            stock_badge = f"🟢 Stok: {stock_count}" if stock_count > 0 else "🔴 Stok Habis"
        else:
            stock_badge = f"🟢 Stok: {stock_count}" if stock_count > 0 else "⚡ Ready"
            
        btn_text = f"{prod.name} | Rp {prod.price:,.0f} [{stock_badge}]".replace(",", ".")
        builder.row(
            InlineKeyboardButton(text=btn_text, callback_data=f"prod_{prod.id}")
        )
    builder.row(
        InlineKeyboardButton(text="🔙 Pilih Kategori Lain", callback_data="user_catalog"),
        InlineKeyboardButton(text="🏠 Menu Utama", callback_data="back_to_main"),
    )
    return builder.as_markup()


def product_detail_kb(
    product: Product,
    is_available: bool,
    user_balance: float = 0.0,
    current_price: float = 0.0,
    has_promo: bool = False,
    is_subscribed: bool = False,
    quantity: int = 1,
    max_quantity: int = 10,
    in_group: bool = False,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    price_to_pay = current_price or float(product.price)
    # Jumlah pembelian (1-10). Default 1 = perilaku lama, tanpa perubahan.
    quantity = max(1, min(int(quantity or 1), max(1, int(max_quantity or 10))))
    total_price = price_to_pay * quantity
    fmt_total = f"Rp {total_price:,.0f}".replace(",", ".")

    if is_available:
        # Stepper jumlah: [➖] [Jumlah: N] [➕] di atas tombol Beli.
        builder.row(
            InlineKeyboardButton(text="➖", callback_data=f"qtyminus_{product.id}"),
            InlineKeyboardButton(
                text=f"Jumlah: {quantity}",
                callback_data=f"qtyinfo_{product.id}",
            ),
            InlineKeyboardButton(text="➕", callback_data=f"qtyplus_{product.id}"),
        )
        if in_group:
            # Di grup: checkout HARUS pindah ke DM bot. Satu tombol URL
            # deep-link (pola sama seperti tombol Beli di broadcast) yang
            # membuka detail produk di DM; invoice tidak pernah terbit
            # di grup. Lihat-lihat produk di grup tetap jalan seperti biasa.
            builder.row(
                InlineKeyboardButton(
                    text="🛒 Checkout di DM Bot",
                    url=f"{BOT_DEEP_LINK_BASE}?start=product_{product.id}",
                )
            )
        else:
            fmt_bal = f"Rp {user_balance:,.0f}".replace(",", ".")
            builder.row(
                InlineKeyboardButton(
                    text=f"💳 Bayar Pakai Saldo (Saldo: {fmt_bal})",
                    callback_data=f"pay_balance_{product.id}"
                )
            )
            if quantity > 1:
                buy_text = f"⚡ Beli {quantity}x — {fmt_total}"
            else:
                buy_text = "⚡ Beli Sekarang via QRIS"
            builder.row(
                InlineKeyboardButton(
                    text=buy_text,
                    callback_data=f"buy_{product.id}"
                )
            )
        if not has_promo:
            builder.row(
                InlineKeyboardButton(
                    text="🎟️ Pakai Kode Diskon / Voucher",
                    callback_data=f"apply_promo_{product.id}"
                )
            )
    else:
        if is_subscribed:
            builder.row(
                InlineKeyboardButton(
                    text="🔕 Batalkan Pengingat",
                    callback_data=f"restock_unalert_{product.id}"
                )
            )
        else:
            builder.row(
                InlineKeyboardButton(
                    text="🔔 Ingatkan Saya Saat Restock",
                    callback_data=f"restock_alert_{product.id}"
                )
            )
        
    builder.row(
        InlineKeyboardButton(
            text="🔙 Kembali ke Daftar",
            callback_data=f"cat_{product.category_id}" if product.category_id else "user_catalog"
        ),
        InlineKeyboardButton(text="🏠 Menu Utama", callback_data="back_to_main"),
    )
    return builder.as_markup()


def insufficient_balance_kb(product_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="➕ Top Up Saldo Sekarang", callback_data="wallet_topup")
    )
    builder.row(
        InlineKeyboardButton(text="⚡ Beli Langsung via QRIS", callback_data=f"buy_{product_id}")
    )
    builder.row(
        InlineKeyboardButton(text="🔙 Kembali ke Detail Produk", callback_data=f"prod_{product_id}")
    )
    return builder.as_markup()


def invoice_kb(invoice_id: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="🔄 Cek Status Pembayaran", callback_data=f"check_trx_{invoice_id}")
    )
    builder.row(
        InlineKeyboardButton(text="📤 Kirim Bukti Pembayaran", callback_data=f"send_proof_{invoice_id}")
    )
    builder.row(
        InlineKeyboardButton(text="⚠️ Ada Kendala? Beri Tahu Admin", callback_data=f"report_issue_{invoice_id}")
    )
    builder.row(
        InlineKeyboardButton(text="💬 Hubungi Admin", url="https://t.me/dasrams")
    )
    builder.row(
        InlineKeyboardButton(text="❌ Batalkan Pesanan", callback_data=f"cancel_trx_{invoice_id}"),
        InlineKeyboardButton(text="💬 Butuh Bantuan?", callback_data="user_help")
    )
    return builder.as_markup()


def review_prompt_kb(invoice_id: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="⭐⭐⭐⭐⭐", callback_data=f"rate_5_{invoice_id}"),
        InlineKeyboardButton(text="⭐⭐⭐⭐", callback_data=f"rate_4_{invoice_id}"),
    )
    builder.row(
        InlineKeyboardButton(text="⭐⭐⭐", callback_data=f"rate_3_{invoice_id}"),
        InlineKeyboardButton(text="⭐⭐", callback_data=f"rate_2_{invoice_id}"),
        InlineKeyboardButton(text="⭐", callback_data=f"rate_1_{invoice_id}"),
    )
    return builder.as_markup()


def contact_admin_kb(invoice_id: Optional[str] = None) -> InlineKeyboardMarkup:
    '''Tombol hubungi admin (URL t.me/dasrams, bisa di-tap).

    Bila invoice_id diisi, tambah tombol callback "Konfirmasi ke Admin" di
    atas tombol hubungi admin: ketukan tombol itu mengirim notifikasi
    konfirmasi pembelian ke admin (tombol URL tidak bisa melaporkan kliknya,
    jadi konfirmasi harus lewat callback di dalam bot).
    '''
    rows = []
    if invoice_id:
        rows.append(
            [
                InlineKeyboardButton(
                    text="✅ Konfirmasi ke Admin",
                    callback_data=f"confirm_admin_{invoice_id}",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text="💬 Hubungi Admin", url="https://t.me/dasrams")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


# Batas panjang teks tombol salin (Bot API: CopyTextButton.text 1-256 karakter).
COPY_TEXT_MAX_LEN = 256


def _copy_label(content: str, index: int, total: int) -> str:
    """Label tombol salin: 'Salin Link' bila isinya URL, 'Salin Akun' bila bukan."""
    base = "Salin Link" if content.strip().startswith("http") else "Salin Akun"
    if total > 1:
        base = f"{base} {index + 1}"
    return f"📋 {base}"


def _add_copy_rows(
    builder: InlineKeyboardBuilder,
    copy_items: Optional[List[str]],
    copy_label: Optional[str] = None,
) -> None:
    """Tambah satu baris tombol salin per item di atas keyboard yang ada.

    copy_label: bila diisi dan hanya ada satu item, label tombol memakai
    nilai ini (mis. 'Salin Konten' buat TEXT_STATIC).
    """
    if not copy_items:
        return
    for index, item in enumerate(copy_items):
        if not item or len(item) > COPY_TEXT_MAX_LEN:
            logger.warning(
                "Tombol salin dilewati: item kosong atau %d karakter (batas %d)",
                len(item or ""),
                COPY_TEXT_MAX_LEN,
            )
            continue
        label = (
            copy_label
            if copy_label and len(copy_items) == 1
            else _copy_label(item, index, len(copy_items))
        )
        builder.row(
            InlineKeyboardButton(
                text=label,
                copy_text=CopyTextButton(text=item),
            )
        )


def copy_only_kb(
    copy_items: Optional[List[str]], label: str = "📋 Salin Akun"
) -> InlineKeyboardMarkup:
    """Keyboard yang hanya berisi tombol salin (mis. pesan garansi)."""
    builder = InlineKeyboardBuilder()
    if copy_items and len(copy_items) == 1 and copy_items[0]:
        item = copy_items[0]
        if len(item) <= COPY_TEXT_MAX_LEN:
            builder.row(
                InlineKeyboardButton(
                    text=label, copy_text=CopyTextButton(text=item)
                )
            )
        else:
            logger.warning(
                "Tombol salin dilewati: item %d karakter (batas %d)",
                len(item),
                COPY_TEXT_MAX_LEN,
            )
    else:
        _add_copy_rows(builder, copy_items)
    return builder.as_markup()


def delivery_kb(
    invoice_id: str,
    confirmed: bool = False,
    copy_items: Optional[List[str]] = None,
    copy_label: Optional[str] = None,
) -> InlineKeyboardMarkup:
    """Tombol pesan pengiriman sukses, pola BWR.

    Sudah terima (konfirmasi ke admin, sekali per invoice) / Komplain
    produk / Chat penjual (relay di dalam bot) / Beri rating / Detail
    pesanan / Kembali ke katalog, ditambah Hubungi Admin (chat manual
    via t.me/dasrams, tetap ada).

    Bila confirmed=True baris "Sudah terima" dihilangkan (sudah ditekan).

    copy_items: isi akun/link per item; tiap item jadi satu tombol
    "Salin" (CopyTextButton) di atas baris lain. Tombol salin bekerja
    di dalam pesan protect_content, tempat blok kode tidak bisa dicopy
    dari HP. Item lebih dari 256 karakter dilewati (batas Bot API) dan
    dicatat ke log.
    """
    builder = InlineKeyboardBuilder()
    _add_copy_rows(builder, copy_items, copy_label)
    if not confirmed:
        builder.row(
            InlineKeyboardButton(
                text="📦 Sudah terima",
                callback_data=f"confirm_admin_{invoice_id}",
            )
        )
    builder.row(
        InlineKeyboardButton(
            text="⚠️ Komplain produk",
            callback_data=f"report_issue_{invoice_id}",
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="💬 Chat penjual", callback_data=f"chat_seller_{invoice_id}"
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⭐ Beri rating", callback_data=f"ask_rate_{invoice_id}"
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="🧾 Detail pesanan", callback_data=f"view_hist_{invoice_id}"
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="🛍️ Kembali ke katalog", callback_data="user_catalog"
        )
    )
    builder.row(
        InlineKeyboardButton(text="💬 Hubungi Admin", url="https://t.me/dasrams")
    )
    return builder.as_markup()


def history_detail_kb(
    invoice_id: str, is_paid: bool, copy_items: Optional[List[str]] = None
) -> InlineKeyboardMarkup:
    """Keyboard detail riwayat; copy_items menambah tombol salin per item di atas."""
    builder = InlineKeyboardBuilder()
    _add_copy_rows(builder, copy_items)
    if is_paid:
        builder.row(
            InlineKeyboardButton(text="⭐ Beri Ulasan", callback_data=f"ask_rate_{invoice_id}"),
            InlineKeyboardButton(text="⚠️ Klaim Garansi / Kendala", callback_data=f"claim_warranty_{invoice_id}"),
        )
    builder.row(
        InlineKeyboardButton(text="🔙 Kembali ke Riwayat", callback_data="user_history"),
        InlineKeyboardButton(text="🏠 Menu Utama", callback_data="back_to_main"),
    )
    return builder.as_markup()


def history_list_kb(transactions: List[Transaction]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for trx in transactions:
        status_icon = "✅" if trx.status == "PAID" else "⏳" if trx.status == "PENDING" else "❌"
        trx_label = "TopUp" if trx.trx_type == "TOPUP" else f"#{trx.id}"
        btn_text = f"{status_icon} {trx_label} - Rp {trx.amount:,.0f}".replace(",", ".")
        builder.row(
            InlineKeyboardButton(text=btn_text, callback_data=f"view_hist_{trx.id}")
        )
    builder.row(
        InlineKeyboardButton(text="🔙 Kembali ke Menu Utama", callback_data="back_to_main")
    )
    return builder.as_markup()


def referral_menu_kb(bot_username: str, user_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    ref_link = f"https://t.me/{bot_username}?start=ref_{user_id}"
    share_url = f"https://t.me/share/url?url={ref_link}&text=Beli%20Akun%20Premium%20Otomatis%20di%20Aeternum%20PremiApp"

    builder.row(
        InlineKeyboardButton(text="🚀 Bagikan Link ke Teman", url=share_url)
    )
    builder.row(
        InlineKeyboardButton(text="🏠 Menu Utama", callback_data="back_to_main"),
    )
    return builder.as_markup()


def back_to_main_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="🏠 Kembali ke Menu Utama", callback_data="back_to_main")
    )
    return builder.as_markup()
