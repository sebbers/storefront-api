"""Demo data: categories, ~20 digital products with images and prices, license key pools and two
demo customers. Idempotent: run it as often as you like and the result is the same.

    uv run python -m scripts.seed

- Categories and products are upserted by slug (name, description, status... follow this file).
- Prices are immutable, so a price is only inserted when the product has no active price with
  the same terms. Changing an amount here adds a new price; it never edits an old one. Active
  prices whose terms are no longer listed here are deactivated, so the public catalog offers
  exactly the prices in this file.
- Images are upserted by (product, position).
- License keys are derived from the product slug, so reruns hit ON CONFLICT DO NOTHING; the
  pool is topped up to KEYS_PER_PRODUCT, never reassigned.
- Demo customers are created once; an existing account is left alone.

Refuses to run with ENV=prod unless --force is given.
"""

import argparse
import hashlib
import sys
from dataclasses import dataclass, field

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.passwords import hash_password
from app.config import get_settings
from app.db import transaction
from app.repositories import catalog as repo

KEYS_PER_PRODUCT = 25
DEMO_PASSWORD = "demo-password-1234"


@dataclass(frozen=True)
class P:
    """A seed price. No interval means one-time; an interval means recurring."""

    amount_cents: int
    interval: str | None = None
    trial_days: int = 0

    @property
    def kind(self) -> str:
        return "one_time" if self.interval is None else "recurring"


@dataclass(frozen=True)
class Product:
    slug: str
    name: str
    category: str
    summary: str
    features: tuple[str, ...]
    prices: tuple[P, ...]
    license: bool = False
    download: bool = True
    status: str = "active"
    images: int = 2
    alts: tuple[str, ...] = field(default=())

    @property
    def description(self) -> str:
        bullets = "\n".join(f"- {f}" for f in self.features)
        return f"{self.summary}\n\n## What you get\n\n{bullets}\n"

    @property
    def download_url(self) -> str | None:
        return f"https://downloads.example.com/{self.slug}/latest" if self.download else None


CATEGORIES: list[tuple[str, str]] = [
    ("desktop-apps", "Desktop Apps"),
    ("plugins", "Plugins & Extensions"),
    ("templates", "Templates"),
    ("courses", "Courses"),
    ("developer-apis", "Developer APIs"),
    ("design-assets", "Design Assets"),
]

PRODUCTS: list[Product] = [
    Product(
        "tidy-desk",
        "TidyDesk",
        "desktop-apps",
        "A file organiser for macOS and Windows that sorts your Downloads folder while you sleep.",
        ("Rules by file type, name and age", "Undo for every move", "Runs in the menu bar or tray"),
        (P(2900),),
        license=True,
    ),
    Product(
        "clipstack",
        "ClipStack Clipboard Manager",
        "desktop-apps",
        "Clipboard history with search, pinned snippets and sync between your machines.",
        ("Unlimited history with full-text search", "Pinned snippets with hotkeys", "End-to-end encrypted sync"),
        (P(1900), P(300, "month", 14), P(2900, "year", 14)),
        license=True,
    ),
    Product(
        "markpad-pro",
        "Markpad Pro",
        "desktop-apps",
        "A distraction-free Markdown editor with live preview, outlines and export to PDF and EPUB.",
        ("Live preview and focus mode", "Export to PDF, EPUB and HTML", "Custom themes"),
        (P(3900),),
        license=True,
        images=3,
    ),
    Product(
        "screenshot-studio",
        "Screenshot Studio",
        "desktop-apps",
        "Capture, annotate and share screenshots and short screen recordings.",
        ("Scrolling capture", "Arrows, blur and step numbers", "GIF and MP4 export"),
        (P(4900), P(500, "month"), P(4900, "year")),
        license=True,
    ),
    Product(
        "backup-buddy",
        "BackupBuddy",
        "desktop-apps",
        "Versioned backups to any S3-compatible bucket, with client-side encryption.",
        ("Incremental, deduplicated backups", "Client-side AES-256 encryption", "Restore any version"),
        (P(800, "month", 30), P(8000, "year", 30)),
        license=True,
    ),
    Product(
        "code-lens-vscode",
        "CodeLens Insights for VS Code",
        "plugins",
        "Inline complexity scores, ownership and churn for every function you open.",
        ("Cyclomatic complexity inline", "Git blame and churn heatmap", "Works offline"),
        (P(1500),),
        license=True,
        images=1,
    ),
    Product(
        "figma-autolayout-kit",
        "Auto Layout Power Tools for Figma",
        "plugins",
        "Batch-edit padding, gaps and constraints across hundreds of frames at once.",
        ("Batch padding and gap edits", "Constraint presets", "Undo-safe operations"),
        (P(1200),),
        download=False,
        images=1,
    ),
    Product(
        "wp-speed-cache",
        "SpeedCache for WordPress",
        "plugins",
        "Page and object caching for WordPress with one-click CDN setup.",
        ("Full-page and object cache", "Image lazy-loading", "Cloudflare and Bunny CDN presets"),
        (P(4900, "year", 7),),
        license=True,
    ),
    Product(
        "lightroom-film-presets",
        "Analog Film Presets for Lightroom",
        "plugins",
        "Forty presets modelled on classic film stocks, tuned for digital raw files.",
        ("40 presets in XMP format", "Mobile and desktop compatible", "Install guide included"),
        (P(2400),),
        images=3,
    ),
    Product(
        "notion-life-os",
        "Life OS Notion Template",
        "templates",
        "Goals, habits, projects and journaling in one connected Notion workspace.",
        ("Goal and habit trackers", "Weekly review dashboard", "Video walkthrough"),
        (P(1900),),
        download=False,
    ),
    Product(
        "saas-landing-kit",
        "SaaS Landing Page Kit",
        "templates",
        "Twelve responsive landing pages in Next.js and Tailwind, ready to customise.",
        ("12 pages, 60+ sections", "Next.js + Tailwind source", "Dark mode"),
        (P(7900), P(14900)),
        images=3,
    ),
    Product(
        "invoice-pack",
        "Freelancer Invoice Pack",
        "templates",
        "Invoice, quote and contract templates for Google Docs, Word and Pages.",
        ("8 invoice designs", "Quote and contract templates", "Editable in Docs, Word and Pages"),
        (P(900),),
        images=1,
    ),
    Product(
        "pitch-deck-template",
        "Seed Round Pitch Deck",
        "templates",
        "A 20-slide investor deck structure with speaker notes, for Keynote and Google Slides.",
        ("20 slides with speaker notes", "Keynote and Google Slides", "Financial model starter"),
        (P(2900),),
        status="draft",
    ),
    Product(
        "postgres-deep-dive",
        "PostgreSQL Deep Dive",
        "courses",
        "Indexes, locking, MVCC and query plans, explained with exercises you run yourself.",
        ("9 hours of video", "40 hands-on exercises", "Certificate of completion"),
        (P(14900), P(1900, "month", 7)),
        download=False,
        images=2,
    ),
    Product(
        "typescript-for-teams",
        "TypeScript for Teams",
        "courses",
        "Adopting strict TypeScript in an existing codebase without stopping feature work.",
        ("Migration playbook", "6 hours of video", "Lint and CI configs"),
        (P(9900),),
        download=False,
    ),
    Product(
        "ui-design-fundamentals",
        "UI Design Fundamentals",
        "courses",
        "Spacing, type, colour and hierarchy for developers who want their apps to look right.",
        ("5 hours of video", "Figma practice files", "Private community access"),
        (P(7900), P(1500, "month")),
        download=False,
    ),
    Product(
        "geocode-api",
        "GeoCode API",
        "developer-apis",
        "Forward and reverse geocoding with a generous free tier and predictable pricing.",
        ("100k requests per month on Pro", "Batch endpoint", "99.9% uptime SLA"),
        (P(2900, "month", 14), P(29000, "year", 14)),
        download=False,
        license=True,
        images=1,
    ),
    Product(
        "pdf-render-api",
        "PDF Render API",
        "developer-apis",
        "HTML in, pixel-perfect PDF out. Headers, footers, page numbers and fonts handled.",
        ("10k renders per month", "Custom fonts", "Webhooks on completion"),
        (P(1900, "month"), P(19000, "year")),
        download=False,
        license=True,
        images=1,
    ),
    Product(
        "line-icons-2000",
        "Line Icons 2000",
        "design-assets",
        "Two thousand consistent line icons in SVG, Figma and icon-font formats.",
        ("2,000 icons on a 24px grid", "SVG, Figma and font", "Commercial licence"),
        (P(3900),),
        images=3,
    ),
    Product(
        "gradient-mesh-pack",
        "Gradient Mesh Backgrounds",
        "design-assets",
        "Sixty high-resolution gradient mesh backgrounds for slides, sites and apps.",
        ("60 backgrounds at 6K", "PNG and JPG", "Commercial licence"),
        (P(1400),),
    ),
    Product(
        "retro-ui-kit",
        "Retro UI Kit (2019 edition)",
        "design-assets",
        "The original retro UI kit. Replaced by newer kits; kept for existing customers.",
        ("120 components", "Sketch source"),
        (P(1900),),
        status="archived",
        images=1,
    ),
]

CUSTOMERS: list[tuple[str, str]] = [
    ("alice@example.com", "Alice Demo"),
    ("bob@example.com", "Bob Demo"),
]


def demo_license_key(slug: str, n: int) -> str:
    digest = hashlib.sha256(f"storefront-demo:{slug}:{n}".encode()).hexdigest().upper()
    return "-".join(digest[i : i + 5] for i in range(0, 25, 5))


@dataclass
class SeedSummary:
    categories: int = 0
    products: int = 0
    prices_added: int = 0
    images: int = 0
    prices_deactivated: int = 0
    keys_added: int = 0
    customers_added: int = 0


def _upsert_category(session: Session, slug: str, name: str, position: int) -> int:
    return int(
        session.execute(
            text(
                "INSERT INTO categories (slug, name, position) VALUES (:slug, :name, :pos)"
                " ON CONFLICT (slug) DO UPDATE SET name = EXCLUDED.name, position = EXCLUDED.position"
                " RETURNING id"
            ),
            {"slug": slug, "name": name, "pos": position},
        ).scalar_one()
    )


def _upsert_product(session: Session, p: Product, category_id: int) -> int:
    return int(
        session.execute(
            text(
                """
                INSERT INTO products (slug, name, description, status, category_id, delivers_license_key, download_url)
                VALUES (:slug, :name, :description, :status, :cat, :lic, :dl)
                ON CONFLICT (slug) DO UPDATE
                   SET name = EXCLUDED.name, description = EXCLUDED.description, status = EXCLUDED.status,
                       category_id = EXCLUDED.category_id, delivers_license_key = EXCLUDED.delivers_license_key,
                       download_url = EXCLUDED.download_url,
                       updated_at = CASE
                           WHEN (products.name, products.description, products.status, products.category_id,
                                 products.delivers_license_key, products.download_url)
                                IS DISTINCT FROM
                                (EXCLUDED.name, EXCLUDED.description, EXCLUDED.status, EXCLUDED.category_id,
                                 EXCLUDED.delivers_license_key, EXCLUDED.download_url)
                           THEN now() ELSE products.updated_at END
                RETURNING id
                """
            ),
            {
                "slug": p.slug,
                "name": p.name,
                "description": p.description,
                "status": p.status,
                "cat": category_id,
                "lic": p.license,
                "dl": p.download_url,
            },
        ).scalar_one()
    )


def _ensure_price(session: Session, product_id: int, price: P) -> bool:
    exists = session.execute(
        text(
            "SELECT EXISTS (SELECT 1 FROM prices WHERE product_id = :pid AND active AND amount_cents = :amt"
            " AND kind = :kind AND interval IS NOT DISTINCT FROM :interval AND interval_count = 1 AND currency = 'USD'"
            " AND trial_days = :trial)"
        ),
        {
            "pid": product_id,
            "amt": price.amount_cents,
            "kind": price.kind,
            "interval": price.interval,
            "trial": price.trial_days,
        },
    ).scalar_one()
    if exists:
        return False
    repo.insert_price(
        session,
        product_id=product_id,
        amount_cents=price.amount_cents,
        currency="USD",
        kind=price.kind,
        interval=price.interval,
        interval_count=1,
        trial_days=price.trial_days,
    )
    return True


def _deactivate_undeclared_prices(session: Session, product_id: int, declared: tuple[P, ...]) -> int:
    """Deactivate active prices whose terms this file no longer lists. Only `active` changes, which
    the price immutability trigger allows."""
    wanted = {(p.amount_cents, p.kind, p.interval, p.trial_days) for p in declared}
    rows = session.execute(
        text(
            "SELECT id, amount_cents, kind, interval, interval_count, trial_days, currency FROM prices"
            " WHERE product_id = :pid AND active ORDER BY id FOR UPDATE"
        ),
        {"pid": product_id},
    ).all()
    stale = [
        int(r.id)
        for r in rows
        if r.interval_count != 1
        or r.currency != "USD"
        or (r.amount_cents, r.kind, r.interval, r.trial_days) not in wanted
    ]
    if stale:
        session.execute(text("UPDATE prices SET active = false WHERE id = ANY(:ids) AND active"), {"ids": stale})
    return len(stale)


def _upsert_image(session: Session, product_id: int, p: Product, position: int) -> None:
    seed = p.slug if position == 0 else f"{p.slug}-{position + 1}"
    alt = p.alts[position] if position < len(p.alts) else f"{p.name}, screenshot {position + 1}"
    session.execute(
        text(
            "INSERT INTO product_images (product_id, url, alt, position) VALUES (:pid, :url, :alt, :pos)"
            " ON CONFLICT (product_id, position) DO UPDATE SET url = EXCLUDED.url, alt = EXCLUDED.alt"
        ),
        {"pid": product_id, "url": f"https://picsum.photos/seed/{seed}/800/600", "alt": alt, "pos": position},
    )


def seed(session: Session) -> SeedSummary:
    summary = SeedSummary()
    category_ids = {}
    for position, (slug, name) in enumerate(CATEGORIES):
        category_ids[slug] = _upsert_category(session, slug, name, position)
        summary.categories += 1

    for p in PRODUCTS:
        product_id = _upsert_product(session, p, category_ids[p.category])
        summary.products += 1
        summary.prices_added += sum(_ensure_price(session, product_id, price) for price in p.prices)
        summary.prices_deactivated += _deactivate_undeclared_prices(session, product_id, p.prices)
        for position in range(p.images):
            _upsert_image(session, product_id, p, position)
            summary.images += 1
        if p.license:
            keys = [demo_license_key(p.slug, n) for n in range(KEYS_PER_PRODUCT)]
            summary.keys_added += repo.insert_license_keys(session, product_id, keys)

    password_hash = hash_password(DEMO_PASSWORD)
    for email, name in CUSTOMERS:
        inserted = session.execute(
            text(
                "INSERT INTO users (email, password_hash, name, role, email_verified_at)"
                " VALUES (:email, :ph, :name, 'customer', now()) ON CONFLICT (email) DO NOTHING RETURNING id"
            ),
            {"email": email, "ph": password_hash, "name": name},
        ).first()
        summary.customers_added += inserted is not None
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Load idempotent demo data")
    parser.add_argument("--force", action="store_true", help="allow running with ENV=prod")
    args = parser.parse_args(argv)
    if get_settings().env == "prod" and not args.force:
        print("Refusing to seed a production database (pass --force if you really mean it)", file=sys.stderr)
        return 2
    with transaction() as session:
        s = seed(session)
    print(
        f"Seeded {s.categories} categories, {s.products} products ({s.images} images); added {s.prices_added} prices"
        f" (deactivated {s.prices_deactivated}), {s.keys_added} license keys, {s.customers_added} customers."
    )
    print(f"Demo customers: {', '.join(e for e, _ in CUSTOMERS)} / password {DEMO_PASSWORD!r}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
