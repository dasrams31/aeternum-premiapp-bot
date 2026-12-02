"""
Aeternum PremiApp Bot - Asynchronous Database CRUD Operations
"""

import uuid
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from bot.services.crypto import encrypt_text, decrypt_text
from .models import (
    Category,
    Product,
    ProductItem,
    PromoCode,
    PromoUsage,
    RestockNotification,
    Review,
    StockSyncEvent,
    Transaction,
    User,
    WarrantyTicket,
)


# ==========================================
# 1. USER, BALANCE & REFERRAL OPERATIONS
# ==========================================
async def get_or_create_user(
    session: AsyncSession,
    user_id: int,
    username: Optional[str] = None,
    first_name: Optional[str] = None,
    is_admin: bool = False,
    referrer_id: Optional[int] = None,
) -> Tuple[User, bool]:
    stmt = select(User).where(User.id == user_id)
    result = await session.execute(stmt)
    user = result.scalar_one_or_none()

    if not user:
        valid_referrer = None
        if referrer_id and referrer_id != user_id:
            ref_stmt = select(User).where(User.id == referrer_id)
            ref_user = (await session.execute(ref_stmt)).scalar_one_or_none()
            if ref_user:
                valid_referrer = referrer_id
                ref_user.total_referrals += 1

        user = User(
            id=user_id,
            username=username,
            first_name=first_name,
            is_admin=is_admin,
            referred_by=valid_referrer,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user, True
    else:
        updated = False
        if username and user.username != username:
            user.username = username
            updated = True
        if first_name and user.first_name != first_name:
            user.first_name = first_name
            updated = True
        if updated:
            await session.commit()
            await session.refresh(user)
        return user, False


async def get_user_by_id(session: AsyncSession, user_id: int) -> Optional[User]:
    stmt = select(User).where(User.id == user_id)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def get_all_user_ids(session: AsyncSession) -> List[int]:
    stmt = select(User.id)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def add_user_balance(
    session: AsyncSession, user_id: int, amount: float
) -> Optional[User]:
    stmt = (
        select(User)
        .where(User.id == user_id)
        .with_for_update()
    )
    res = await session.execute(stmt)
    user = res.scalar_one_or_none()
    if user:
        user.balance = float(user.balance or 0.0) + amount
        await session.commit()
        await session.refresh(user)
    return user


def compute_referral_discount(referral_balance: float, amount_after_voucher: float) -> float:
    """Diskon 10% dari harga setelah voucher, dibayar dari saldo komisi.

    Dibatasi saldo yang tersedia; 0 bila saldo kosong atau harga <= 0.
    Dibulatkan ke bawah ke rupiah penuh.
    """
    if amount_after_voucher <= 0 or referral_balance <= 0:
        return 0.0
    return float(min(int(amount_after_voucher // 10), int(referral_balance)))


async def deduct_referral_balance_atomic(
    session: AsyncSession, user_id: int, amount: float
) -> float:
    """Potong saldo komisi sebesar amount (dibatasi saldo yang ada, tidak
    pernah negatif). Kembalikan jumlah yang benar-benar terpotong."""
    stmt = (
        select(User)
        .where(User.id == user_id)
        .with_for_update()
    )
    res = await session.execute(stmt)
    user = res.scalar_one_or_none()
    if not user or amount <= 0:
        return 0.0
    balance = float(user.referral_balance or 0.0)
    deducted = min(balance, float(amount))
    user.referral_balance = balance - deducted
    await session.commit()
    await session.refresh(user)
    return deducted


async def deduct_user_balance_atomic(
    session: AsyncSession, user_id: int, amount: float
) -> bool:
    stmt = (
        select(User)
        .where(User.id == user_id)
        .with_for_update()
    )
    res = await session.execute(stmt)
    user = res.scalar_one_or_none()

    if not user or float(user.balance or 0.0) < amount:
        return False

    user.balance = float(user.balance) - amount
    await session.commit()
    await session.refresh(user)
    return True


async def add_referral_commission(
    session: AsyncSession, referrer_id: int, commission_amount: float
) -> Optional[User]:
    stmt = (
        select(User)
        .where(User.id == referrer_id)
        .with_for_update()
    )
    res = await session.execute(stmt)
    user = res.scalar_one_or_none()
    if user:
        user.referral_balance = float(user.referral_balance or 0.0) + commission_amount
        await session.commit()
        await session.refresh(user)
    return user


# ==========================================
# 2. PROMO CODE & DISCOUNT OPERATIONS
# ==========================================
async def create_promo_code(
    session: AsyncSession,
    code: str,
    discount_type: str,
    discount_value: float,
    min_purchase: float = 0.0,
    max_discount: Optional[float] = None,
    max_usage: int = 100,
    expired_at: Optional[datetime] = None,
) -> PromoCode:
    promo = PromoCode(
        code=code.strip().upper(),
        discount_type=discount_type.upper(),
        discount_value=discount_value,
        min_purchase=min_purchase,
        max_discount=max_discount,
        max_usage=max_usage,
        expired_at=expired_at,
    )
    session.add(promo)
    await session.commit()
    await session.refresh(promo)
    return promo


async def validate_and_apply_promo(
    session: AsyncSession,
    code_str: str,
    user_id: int,
    original_price: float,
) -> Tuple[bool, str, float, Optional[PromoCode]]:
    code_clean = code_str.strip().upper()
    stmt = select(PromoCode).where(PromoCode.code == code_clean)
    result = await session.execute(stmt)
    promo = result.scalar_one_or_none()

    if not promo or not promo.is_active:
        return False, "❌ Kode promo tidak ditemukan atau sudah tidak aktif.", 0.0, None

    if promo.expired_at and promo.expired_at < datetime.utcnow():
        return False, "❌ Masa berlaku kode promo ini telah berakhir.", 0.0, None

    if promo.used_count >= promo.max_usage:
        return False, "❌ Kuota penggunaan kode promo ini sudah habis.", 0.0, None

    if original_price < float(promo.min_purchase):
        return (
            False,
            f"❌ Minimal pembelian untuk promo ini adalah Rp {promo.min_purchase:,.0f}.".replace(",", "."),
            0.0,
            None,
        )

    usage_stmt = (
        select(PromoUsage)
        .where(PromoUsage.promo_id == promo.id)
        .where(PromoUsage.user_id == user_id)
    )
    existing_usage = (await session.execute(usage_stmt)).scalar_one_or_none()
    if existing_usage:
        return False, "❌ Anda sudah pernah menggunakan kode promo ini sebelumnya.", 0.0, None

    if promo.discount_type == "PERCENT":
        discount = original_price * (float(promo.discount_value) / 100.0)
        if promo.max_discount and discount > float(promo.max_discount):
            discount = float(promo.max_discount)
    else:
        discount = float(promo.discount_value)
        if discount > original_price:
            discount = original_price

    return True, f"✅ Kupon valid! Potongan diskon Rp {discount:,.0f}.".replace(",", "."), discount, promo


async def record_promo_usage(
    session: AsyncSession,
    promo_id: int,
    user_id: int,
    transaction_id: str,
    discount_amount: float,
) -> None:
    promo_stmt = select(PromoCode).where(PromoCode.id == promo_id)
    promo = (await session.execute(promo_stmt)).scalar_one_or_none()
    if promo:
        promo.used_count += 1

    usage = PromoUsage(
        promo_id=promo_id,
        user_id=user_id,
        transaction_id=transaction_id,
        discount_amount=discount_amount,
    )
    session.add(usage)
    await session.commit()


# ==========================================
# 3. CATEGORY OPERATIONS
# ==========================================
async def get_categories(
    session: AsyncSession, only_active: bool = True
) -> List[Category]:
    stmt = select(Category)
    if only_active:
        stmt = stmt.where(Category.is_active.is_(True))
    stmt = stmt.order_by(Category.id.asc())
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def create_category(
    session: AsyncSession, name: str, description: Optional[str] = None
) -> Category:
    category = Category(name=name, description=description)
    session.add(category)
    await session.commit()
    await session.refresh(category)
    return category


# ==========================================
# 4. PRODUCT OPERATIONS
# ==========================================
async def get_products_by_category(
    session: AsyncSession, category_id: int, only_active: bool = True
) -> List[Product]:
    stmt = select(Product).where(Product.category_id == category_id)
    if only_active:
        stmt = stmt.where(Product.is_active.is_(True))
    stmt = stmt.order_by(Product.id.asc())
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_product_by_id(
    session: AsyncSession, product_id: int
) -> Optional[Product]:
    stmt = select(Product).where(Product.id == product_id)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def create_product(
    session: AsyncSession,
    category_id: int,
    name: str,
    price: float,
    product_type: str,
    duration_days: Optional[int] = 30,
    duration_label: Optional[str] = None,
    description: Optional[str] = None,
    text_content: Optional[str] = None,
    telegram_file_id: Optional[str] = None,
    vip_chat_id: Optional[int] = None,
    warranty_type: str = "NONE",
    warranty_note: Optional[str] = None,
) -> Product:
    product = Product(
        category_id=category_id,
        name=name,
        price=price,
        product_type=product_type,
        duration_days=duration_days,
        duration_label=duration_label,
        description=description,
        text_content=text_content,
        telegram_file_id=telegram_file_id,
        vip_chat_id=vip_chat_id,
        warranty_type=warranty_type,
        warranty_note=warranty_note,
    )
    session.add(product)
    await session.commit()
    await session.refresh(product)
    return product


async def update_product_duration(
    session: AsyncSession,
    product_id: int,
    duration_days: Optional[int],
    duration_label: str,
) -> Optional[Product]:
    product = await get_product_by_id(session, product_id)
    if product:
        product.duration_days = duration_days
        product.duration_label = duration_label
        await session.commit()
        await session.refresh(product)
    return product


async def delete_product(
    session: AsyncSession,
    product_id: int,
) -> bool:
    product = await get_product_by_id(session, product_id)
    if product:
        await session.delete(product)
        await session.commit()
        return True
    return False


async def update_product_warranty(
    session: AsyncSession,
    product_id: int,
    warranty_type: str,
    warranty_note: Optional[str] = None,
) -> Optional[Product]:
    product = await get_product_by_id(session, product_id)
    if product:
        product.warranty_type = warranty_type
        product.warranty_note = warranty_note
        await session.commit()
        await session.refresh(product)
    return product


async def get_product_buyers(
    session: AsyncSession, product_id: int
) -> List[int]:
    """Mengambil list User ID pembeli yang pernah membeli produk ini (berstatus PAID)."""
    stmt = (
        select(Transaction.user_id)
        .where(
            Transaction.product_id == product_id,
            Transaction.status == "PAID",
        )
        .distinct()
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


# ==========================================
# 5. PRODUCT ITEM & TEMPORARY STOCK RESERVATION
# ==========================================
async def count_available_stock(
    session: AsyncSession, product_id: int
) -> int:
    now = datetime.utcnow()
    stmt = (
        select(func.count(ProductItem.id))
        .where(ProductItem.product_id == product_id)
        .where(ProductItem.is_sold.is_(False))
        .where(
            or_(
                ProductItem.reserved_until.is_(None),
                ProductItem.reserved_until < now,
            )
        )
    )
    result = await session.execute(stmt)
    return result.scalar_one() or 0


async def add_stock_items_bulk(
    session: AsyncSession, product_id: int, contents: List[str]
) -> int:
    items = [
        ProductItem(product_id=product_id, content=encrypt_text(content.strip()))
        for content in contents
        if content.strip()
    ]
    if not items:
        return 0
    session.add_all(items)
    await session.commit()
    return len(items)


async def get_available_stock_items(
    session: AsyncSession, product_id: int, limit: int = 50
) -> List[Tuple[int, str]]:
    """Mengambil daftar ID dan isi teks (terdekripsi) dari stok yang belum terjual."""
    now = datetime.utcnow()
    stmt = (
        select(ProductItem)
        .where(ProductItem.product_id == product_id)
        .where(ProductItem.is_sold.is_(False))
        .where(
            or_(
                ProductItem.reserved_until.is_(None),
                ProductItem.reserved_until < now,
            )
        )
        .order_by(ProductItem.id.asc())
        .limit(limit)
    )
    res = await session.execute(stmt)
    items = res.scalars().all()
    result = []
    for it in items:
        try:
            decrypted = decrypt_text(it.content)
        except Exception:
            decrypted = it.content
        result.append((it.id, decrypted))
    return result


async def pull_stock_items(
    session: AsyncSession, product_id: int, count: int = 1
) -> List[str]:
    """Mengambil dan mengeluarkan stok untuk admin (otomatis ditandai terjual manual oleh admin)."""
    now = datetime.utcnow()
    stmt = (
        select(ProductItem)
        .where(ProductItem.product_id == product_id)
        .where(ProductItem.is_sold.is_(False))
        .where(
            or_(
                ProductItem.reserved_until.is_(None),
                ProductItem.reserved_until < now,
            )
        )
        .order_by(ProductItem.id.asc())
        .limit(count)
    )
    res = await session.execute(stmt)
    items = list(res.scalars().all())
    if not items:
        return []

    pulled_contents = []
    ts = datetime.utcnow().strftime("%Y%m%d%H%M%S")
    for it in items:
        try:
            decrypted = decrypt_text(it.content)
        except Exception:
            decrypted = it.content
        pulled_contents.append(decrypted)
        it.is_sold = True
        it.sold_at = now
        it.transaction_id = f"ADM-PULL-{ts}"

    await session.commit()
    return pulled_contents


async def reduce_stock_items(
    session: AsyncSession, product_id: int, count: int = 1
) -> int:
    """Menghapus permanen sejumlah item stok yang belum terjual (mengurangi kuantitas)."""
    now = datetime.utcnow()
    stmt = (
        select(ProductItem)
        .where(ProductItem.product_id == product_id)
        .where(ProductItem.is_sold.is_(False))
        .where(
            or_(
                ProductItem.reserved_until.is_(None),
                ProductItem.reserved_until < now,
            )
        )
        .order_by(ProductItem.id.desc())
        .limit(count)
    )
    res = await session.execute(stmt)
    items = list(res.scalars().all())
    if not items:
        return 0

    for it in items:
        await session.delete(it)

    await session.commit()
    return len(items)


async def clear_all_stock_items(
    session: AsyncSession, product_id: int
) -> int:
    """Menghapus seluruh stok yang belum terjual untuk produk tertentu."""
    now = datetime.utcnow()
    stmt = (
        select(ProductItem)
        .where(ProductItem.product_id == product_id)
        .where(ProductItem.is_sold.is_(False))
        .where(
            or_(
                ProductItem.reserved_until.is_(None),
                ProductItem.reserved_until < now,
            )
        )
    )
    res = await session.execute(stmt)
    items = list(res.scalars().all())
    for it in items:
        await session.delete(it)

    await session.commit()
    return len(items)


def _emit_stock_sync_event(
    session: AsyncSession,
    product_id: int,
    kind: str,
    delta: Optional[int] = None,
    target: Optional[int] = None,
    ref: Optional[str] = None,
) -> StockSyncEvent:
    """Antrekan event stok ke outbox (ikut commit transaksi pemanggil)."""
    ev = StockSyncEvent(
        event_id=uuid.uuid4().hex,
        product_id=product_id,
        kind=kind,
        delta=delta,
        target=target,
        ref=ref,
    )
    session.add(ev)
    return ev


async def max_order_quantity(
    session: AsyncSession, product: Product
) -> int:
    """Batas atas jumlah pembelian (1-10) untuk satu transaksi.

    TEXT_STOCK dibatasi stok tersedia (maksimal 10); tipe lain selalu 10.
    """
    if product.product_type == "TEXT_STOCK":
        stock = await count_available_stock(session=session, product_id=product.id)
        return max(0, min(stock, 10))
    return 10


async def reserve_stock_item_atomic(
    session: AsyncSession, product_id: int, transaction_id: str, duration_minutes: int = 15
) -> Optional[ProductItem]:
    now = datetime.utcnow()
    stmt = (
        select(ProductItem)
        .where(ProductItem.product_id == product_id)
        .where(ProductItem.is_sold.is_(False))
        .where(
            or_(
                ProductItem.reserved_until.is_(None),
                ProductItem.reserved_until < now,
            )
        )
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    result = await session.execute(stmt)
    item = result.scalar_one_or_none()

    if item:
        item.reserved_by_trx = transaction_id
        item.reserved_until = now + timedelta(minutes=duration_minutes)
        _emit_stock_sync_event(session, product_id, "delta", delta=-1, ref=transaction_id)
        await session.commit()
        await session.refresh(item)

    return item


async def reserve_stock_items_atomic(
    session: AsyncSession,
    product_id: int,
    transaction_id: str,
    quantity: int,
    duration_minutes: int = 15,
) -> Optional[List[ProductItem]]:
    """Reserve N item stok secara atomik untuk satu invoice.

    Mengunci N item tersedia (SKIP LOCKED). Bila yang didapat < N, TIDAK
    ada yang di-reserve (lock dilepas via rollback) dan return None, supaya
    pemanggil tidak pernah membuat invoice setengah. Event sync delta -N
    di-emit sekali untuk seluruh batch.
    """
    if quantity < 1:
        return None
    now = datetime.utcnow()
    stmt = (
        select(ProductItem)
        .where(ProductItem.product_id == product_id)
        .where(ProductItem.is_sold.is_(False))
        .where(
            or_(
                ProductItem.reserved_until.is_(None),
                ProductItem.reserved_until < now,
            )
        )
        .with_for_update(skip_locked=True)
        .limit(quantity)
    )
    result = await session.execute(stmt)
    items = list(result.scalars().all())

    if len(items) < quantity:
        # Stok kurang: lepas lock, jangan reserve apa pun.
        await session.rollback()
        return None

    for item in items:
        item.reserved_by_trx = transaction_id
        item.reserved_until = now + timedelta(minutes=duration_minutes)
    _emit_stock_sync_event(
        session, product_id, "delta", delta=-len(items), ref=transaction_id
    )
    await session.commit()
    for item in items:
        await session.refresh(item)
    return items


async def release_reserved_stock(
    session: AsyncSession, transaction_id: str
) -> bool:
    probe = await session.execute(
        select(ProductItem.product_id)
        .where(ProductItem.reserved_by_trx == transaction_id)
        .where(ProductItem.is_sold.is_(False))
        .limit(1)
    )
    product_id = probe.scalar_one_or_none()
    stmt = (
        update(ProductItem)
        .where(ProductItem.reserved_by_trx == transaction_id)
        .where(ProductItem.is_sold.is_(False))
        .values(reserved_by_trx=None, reserved_until=None)
    )
    res = await session.execute(stmt)
    released_count = res.rowcount or 0
    released = released_count > 0
    if released and product_id is not None:
        # Emit delta sebesar jumlah item yang benar-benar dilepas (bukan 1),
        # supaya stok toko sinkron dengan benar untuk pesanan multi-item.
        _emit_stock_sync_event(
            session, product_id, "delta", delta=released_count, ref=transaction_id
        )
    await session.commit()
    return released


async def finalize_reserved_stock_multi(
    session: AsyncSession,
    product_id: int,
    transaction_id: str,
    quantity: int = 1,
) -> List[ProductItem]:
    """Finalisasi SEMUA item milik satu invoice menjadi TERJUAL.

    Ambil dulu item yang ter-reserve untuk trx ini (maksimal quantity),
    lalu lengkapi dari stok bebas bila reservasi kurang (fallback lama).
    Item fallback ikut emit sync delta -1 karena belum pernah di-reserve.
    Bila total yang didapat < quantity, TIDAK ada yang ditandai terjual
    (lock dilepas, return []) supaya tidak terjadi pengiriman sebagian.
    Konten tiap item didekripsi sebelum dikembalikan. List kosong = stok
    benar-benar habis.

    IDEMPOTEN: item yang SUDAH terjual atas invoice ini dipakai ulang dulu.
    Percobaan deliver sebelumnya bisa saja sudah memfinalisasi item lalu
    gagal mengirim DM ke pembeli (chat tidak ditemukan) — pemanggilan ulang
    untuk invoice yang sama TIDAK BOLEH memakan stok segar lagi. Total item
    yang pernah ditandai terjual untuk satu invoice tidak pernah melebihi
    quantity.
    """
    if quantity < 1:
        return []
    # 0. Pakai ulang item yang sudah terjual atas invoice ini (bila ada).
    stmt_sold = (
        select(ProductItem)
        .where(ProductItem.product_id == product_id)
        .where(ProductItem.transaction_id == transaction_id)
        .where(ProductItem.is_sold.is_(True))
        .order_by(ProductItem.id)
        .limit(quantity)
    )
    res_sold = await session.execute(stmt_sold)
    reused = list(res_sold.scalars().all())
    if len(reused) >= quantity:
        for item in reused[:quantity]:
            # Refresh dulu: objek yang sama bisa saja sudah memegang konten
            # terdekripsi di identity map dari pemanggilan sebelumnya.
            await session.refresh(item)
            item.content = decrypt_text(item.content)
        return reused[:quantity]

    need = quantity - len(reused)
    stmt = (
        select(ProductItem)
        .where(ProductItem.reserved_by_trx == transaction_id)
        .where(ProductItem.is_sold.is_(False))
        .with_for_update(skip_locked=True)
        .limit(need)
    )
    res = await session.execute(stmt)
    fresh = list(res.scalars().all())

    if len(reused) + len(fresh) < quantity:
        now = datetime.utcnow()
        stmt_fallback = (
            select(ProductItem)
            .where(ProductItem.product_id == product_id)
            .where(ProductItem.is_sold.is_(False))
            .where(
                or_(
                    ProductItem.reserved_until.is_(None),
                    ProductItem.reserved_until < now,
                )
            )
            .with_for_update(skip_locked=True)
            .limit(quantity - len(reused) - len(fresh))
        )
        res_fallback = await session.execute(stmt_fallback)
        fresh.extend(list(res_fallback.scalars().all()))

    if len(reused) + len(fresh) < quantity:
        # Stok kurang: jangan tandai apa pun sebagai terjual.
        # (Item yang sudah terjual atas invoice ini pada percobaan
        # sebelumnya tetap terjual; rollback hanya membatalkan
        # perubahan yang belum di-commit pada percobaan ini.)
        await session.rollback()
        return []

    fallback_count = quantity - len(reused) - sum(
        1 for it in fresh if it.reserved_by_trx == transaction_id
    )
    for _ in range(fallback_count):
        # Fallback mengambil item tanpa reservasi: belum ada event -1.
        _emit_stock_sync_event(
            session, product_id, "delta", delta=-1, ref=transaction_id
        )

    for item in fresh:
        item.is_sold = True
        item.sold_at = datetime.utcnow()
        item.transaction_id = transaction_id
        item.reserved_by_trx = None
        item.reserved_until = None
    await session.commit()
    items = reused + fresh
    for item in items:
        await session.refresh(item)
        # Dekripsi konten sebelum digunakan di fulfillment
        item.content = decrypt_text(item.content)

    return items


async def finalize_reserved_stock(
    session: AsyncSession, product_id: int, transaction_id: str
) -> Optional[ProductItem]:
    items = await finalize_reserved_stock_multi(
        session, product_id, transaction_id, quantity=1
    )
    return items[0] if items else None


async def release_all_expired_reservations(session: AsyncSession) -> int:
    now = datetime.utcnow()
    probe = await session.execute(
        select(ProductItem.product_id, func.count(ProductItem.id))
        .where(ProductItem.is_sold.is_(False))
        .where(ProductItem.reserved_until.is_not(None))
        .where(ProductItem.reserved_until < now)
        .group_by(ProductItem.product_id)
    )
    per_product = probe.all()
    stmt = (
        update(ProductItem)
        .where(ProductItem.is_sold.is_(False))
        .where(ProductItem.reserved_until.is_not(None))
        .where(ProductItem.reserved_until < now)
        .values(reserved_by_trx=None, reserved_until=None)
    )
    res = await session.execute(stmt)
    total = res.rowcount or 0
    if total > 0:
        for product_id, count in per_product:
            _emit_stock_sync_event(session, product_id, "delta", delta=int(count), ref="cleaner")
    await session.commit()
    return total


# ==========================================
# 6. RESTOCK NOTIFICATION OPERATIONS
# ==========================================
async def subscribe_restock_alert(
    session: AsyncSession, product_id: int, user_id: int
) -> Tuple[bool, str]:
    """Mendaftarkan pengguna ke antrian pengingat restock."""
    stmt = (
        select(RestockNotification)
        .where(RestockNotification.product_id == product_id)
        .where(RestockNotification.user_id == user_id)
        .where(RestockNotification.is_notified.is_(False))
    )
    existing = (await session.execute(stmt)).scalar_one_or_none()
    if existing:
        return False, "Anda sudah terdaftar dalam antrian pengingat restock produk ini!"

    alert = RestockNotification(product_id=product_id, user_id=user_id)
    session.add(alert)
    await session.commit()
    return True, "✅ Berhasil! Bot akan mengirimkan pesan saat produk ini sudah restock."


async def get_and_clear_restock_subscribers(
    session: AsyncSession, product_id: int
) -> List[int]:
    """Mengambil seluruh user_id yang menunggu dan menandainya sebagai sudah dinotifikasi."""
    stmt = (
        select(RestockNotification)
        .where(RestockNotification.product_id == product_id)
        .where(RestockNotification.is_notified.is_(False))
    )
    res = await session.execute(stmt)
    alerts = list(res.scalars().all())

    user_ids = []
    now = datetime.utcnow()
    for al in alerts:
        user_ids.append(al.user_id)
        al.is_notified = True
        al.notified_at = now

    if alerts:
        await session.commit()

    return user_ids


async def get_restock_subscriber_ids(
    session: AsyncSession, product_id: int
) -> List[int]:
    """ID user yang menunggu restock produk ini (TANPA membersihkan daftar).

    Dipakai broadcast_restock_event untuk mengecualikan subscriber dari DM
    broadcast umum (aturan anti-ganda: subscriber hanya dapat notifikasi
    subscriber-nya)."""
    stmt = (
        select(RestockNotification.user_id)
        .where(RestockNotification.product_id == product_id)
        .where(RestockNotification.is_notified.is_(False))
    )
    res = await session.execute(stmt)
    return list(res.scalars().all())


async def is_restock_subscribed(
    session: AsyncSession, product_id: int, user_id: int
) -> bool:
    """Apakah user sedang terdaftar sebagai penunggu restock produk ini."""
    stmt = (
        select(RestockNotification)
        .where(RestockNotification.product_id == product_id)
        .where(RestockNotification.user_id == user_id)
        .where(RestockNotification.is_notified.is_(False))
    )
    existing = (await session.execute(stmt)).scalar_one_or_none()
    return existing is not None


async def unsubscribe_restock_alert(
    session: AsyncSession, product_id: int, user_id: int
) -> Tuple[bool, str]:
    """Membatalkan pengingat restock (tombol 'Batalkan Pengingat')."""
    stmt = (
        select(RestockNotification)
        .where(RestockNotification.product_id == product_id)
        .where(RestockNotification.user_id == user_id)
        .where(RestockNotification.is_notified.is_(False))
    )
    existing = (await session.execute(stmt)).scalar_one_or_none()
    if not existing:
        return False, "Anda belum terdaftar dalam antrian pengingat restock produk ini."
    await session.delete(existing)
    await session.commit()
    return True, "🔕 Pengingat restock dibatalkan."


# ==========================================
# 7. TRANSACTION OPERATIONS & EXPORT
# ==========================================
async def create_transaction(
    session: AsyncSession,
    invoice_id: str,
    user_id: int,
    amount: float,
    product_id: Optional[int] = None,
    trx_type: str = "PURCHASE",
    payment_method: str = "QRIS",
    original_amount: float = 0.0,
    discount_amount: float = 0.0,
    referral_discount: float = 0.0,
    promo_code: Optional[str] = None,
    qris_string: Optional[str] = None,
    qris_image_url: Optional[str] = None,
    gateway_reference: Optional[str] = None,
    expired_at: Optional[datetime] = None,
    telegram_message_id: Optional[int] = None,
    quantity: int = 1,
) -> Transaction:
    trx = Transaction(
        id=invoice_id,
        user_id=user_id,
        product_id=product_id,
        trx_type=trx_type,
        payment_method=payment_method,
        original_amount=original_amount or amount,
        discount_amount=discount_amount,
        referral_discount=referral_discount,
        promo_code=promo_code,
        amount=amount,
        quantity=max(1, int(quantity or 1)),
        qris_string=qris_string,
        qris_image_url=qris_image_url,
        gateway_reference=gateway_reference,
        status="PENDING",
        expired_at=expired_at,
        telegram_message_id=telegram_message_id,
    )
    session.add(trx)
    await session.commit()
    await session.refresh(trx)
    return trx


async def update_transaction_message_id(
    session: AsyncSession,
    transaction_id: str,
    message_id: int,
) -> None:
    stmt = (
        update(Transaction)
        .where(Transaction.id == transaction_id)
        .values(telegram_message_id=message_id)
    )
    await session.execute(stmt)
    await session.commit()


async def get_transaction_by_id(
    session: AsyncSession, transaction_id: str
) -> Optional[Transaction]:
    stmt = select(Transaction).where(Transaction.id == transaction_id)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def get_pending_transaction_by_exact_amount(
    session: AsyncSession, amount: float
) -> Optional[Transaction]:
    """Mencari transaksi PENDING dengan nominal yang cocok.

    Invoice tidak lagi kedaluwarsa: expired_at NULL = berlaku selamanya.
    """
    now = datetime.utcnow()
    stmt = (
        select(Transaction)
        .where(Transaction.status == "PENDING")
        .where(Transaction.amount == amount)
        .where(or_(Transaction.expired_at.is_(None), Transaction.expired_at > now))
        .order_by(Transaction.created_at.desc())
        .limit(1)
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def mark_transaction_paid(
    session: AsyncSession,
    transaction_id: str,
    delivered_content: Optional[str] = None,
    expires_service_at: Optional[datetime] = None,
) -> Optional[Transaction]:
    trx = await get_transaction_by_id(session, transaction_id)
    if trx:
        trx.status = "PAID"
        trx.paid_at = datetime.now(timezone.utc)
        if delivered_content:
            trx.delivered_content = delivered_content
        if expires_service_at:
            trx.expires_service_at = expires_service_at
        await session.commit()
        await session.refresh(trx)
    return trx


async def get_user_transactions(
    session: AsyncSession, user_id: int, limit: int = 10
) -> List[Transaction]:
    stmt = (
        select(Transaction)
        .where(Transaction.user_id == user_id)
        .order_by(Transaction.created_at.desc())
        .limit(limit)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_all_paid_transactions_for_export(
    session: AsyncSession, limit: int = 2000
) -> List[Tuple[Transaction, Optional[Product], User]]:
    """Mengambil data transaksi lengkap untuk diexport ke CSV / Excel."""
    stmt = (
        select(Transaction, Product, User)
        .join(User, Transaction.user_id == User.id)
        .outerjoin(Product, Transaction.product_id == Product.id)
        .where(Transaction.status == "PAID")
        .order_by(Transaction.created_at.desc())
        .limit(limit)
    )
    res = await session.execute(stmt)
    return list(res.all())


# ==========================================
# 8. SUBSCRIPTION EXPIRY REMINDERS
# ==========================================
async def get_due_subscription_reminders(
    session: AsyncSession,
) -> Tuple[List[Transaction], List[Transaction]]:
    """
    Mengambil transaksi yang perlu dikirim reminder H-3 dan H-1.
    Returns: (h3_list, h1_list)
    """
    now = datetime.utcnow()
    h3_cutoff = now + timedelta(days=3)
    h1_cutoff = now + timedelta(days=1)

    # H-3 Reminders: Sisa waktu <= 3 hari dan > 1 hari, reminder_h3_sent = False
    stmt_h3 = (
        select(Transaction)
        .where(Transaction.status == "PAID")
        .where(Transaction.expires_service_at.is_not(None))
        .where(Transaction.expires_service_at <= h3_cutoff)
        .where(Transaction.expires_service_at > h1_cutoff)
        .where(Transaction.reminder_h3_sent.is_(False))
    )
    h3_res = await session.execute(stmt_h3)
    h3_list = list(h3_res.scalars().all())

    # H-1 Reminders: Sisa waktu <= 1 hari dan > now, reminder_h1_sent = False
    stmt_h1 = (
        select(Transaction)
        .where(Transaction.status == "PAID")
        .where(Transaction.expires_service_at.is_not(None))
        .where(Transaction.expires_service_at <= h1_cutoff)
        .where(Transaction.expires_service_at > now)
        .where(Transaction.reminder_h1_sent.is_(False))
    )
    h1_res = await session.execute(stmt_h1)
    h1_list = list(h1_res.scalars().all())

    return h3_list, h1_list


async def mark_reminder_sent(
    session: AsyncSession, transaction_id: str, reminder_type: str
) -> None:
    trx = await get_transaction_by_id(session, transaction_id)
    if trx:
        if reminder_type == "H3":
            trx.reminder_h3_sent = True
        elif reminder_type == "H1":
            trx.reminder_h1_sent = True
        await session.commit()


# ==========================================
# 9. REVIEW & TESTIMONIAL OPERATIONS
# ==========================================
async def create_review(
    session: AsyncSession,
    transaction_id: str,
    user_id: int,
    product_id: int,
    rating: int,
    comment: Optional[str] = None,
) -> Review:
    review = Review(
        transaction_id=transaction_id,
        user_id=user_id,
        product_id=product_id,
        rating=rating,
        comment=comment,
    )
    session.add(review)
    await session.commit()
    await session.refresh(review)
    return review


async def get_review_by_transaction(
    session: AsyncSession, transaction_id: str
) -> Optional[Review]:
    stmt = select(Review).where(Review.transaction_id == transaction_id)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


# ==========================================
# 10. WARRANTY TICKET OPERATIONS
# ==========================================
async def create_warranty_ticket(
    session: AsyncSession,
    ticket_code: str,
    transaction_id: str,
    user_id: int,
    product_id: int,
    issue_description: str,
    proof_file_id: Optional[str] = None,
) -> WarrantyTicket:
    ticket = WarrantyTicket(
        ticket_code=ticket_code,
        transaction_id=transaction_id,
        user_id=user_id,
        product_id=product_id,
        issue_description=issue_description,
        proof_file_id=proof_file_id,
        status="OPEN",
    )
    session.add(ticket)
    await session.commit()
    await session.refresh(ticket)
    return ticket


async def get_warranty_ticket_by_code(
    session: AsyncSession, ticket_code: str
) -> Optional[WarrantyTicket]:
    stmt = select(WarrantyTicket).where(WarrantyTicket.ticket_code == ticket_code)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def resolve_warranty_ticket(
    session: AsyncSession,
    ticket_code: str,
    status: str,
    admin_notes: Optional[str] = None,
    replacement_content: Optional[str] = None,
) -> Optional[WarrantyTicket]:
    ticket = await get_warranty_ticket_by_code(session, ticket_code)
    if ticket:
        ticket.status = status
        ticket.admin_notes = admin_notes
        ticket.replacement_content = replacement_content
        ticket.resolved_at = datetime.utcnow()
        await session.commit()
        await session.refresh(ticket)
    return ticket
