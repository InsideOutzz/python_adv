import json
import os
import threading
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path

import stripe
from flask import (
    Flask,
    abort,
    redirect,
    render_template,
    request,
    url_for,
)

app = Flask(__name__)

# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
SOLD_FILE = BASE_DIR / "sold.json"
PAINTINGS_FILE = BASE_DIR / "paintings.json"

stripe.api_key = os.environ.get("STRIPE_SECRET_KEY", "")
WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")

CURRENCY = os.environ.get("CURRENCY", "eur").lower()

SYMBOLS = {
    "eur": "€",
    "usd": "$",
    "gbp": "£",
}

if CURRENCY not in SYMBOLS:
    raise RuntimeError("Unsupported currency.")

SITE = {
    "artist": "Don Qerimi",
    "email": "donqerimi12@gmail.com",
    "currency": "eur",
}

SHIP_TO = [
    country.strip().upper()
    for country in os.environ.get(
        "SHIP_TO", "US,GB,DE,FR,IT,NL,AT,CH"
    ).split(",")
    if country.strip()
]

lock = threading.RLock()


# --------------------------------------------------
# FILE MANAGEMENT
# --------------------------------------------------

def load_sold():
    if not SOLD_FILE.exists():
        return set()

    try:
        with SOLD_FILE.open("r", encoding="utf-8") as file:
            data = json.load(file)

        if not isinstance(data, list):
            raise ValueError("Invalid sold.json format.")

        return set(data)

    except (json.JSONDecodeError, OSError) as exc:
        app.logger.error("Could not read sold.json: %s", exc)
        raise RuntimeError("Sold inventory could not be loaded.") from exc


def save_sold(sold):
    """Atomically save sold paintings."""

    temp_path = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=BASE_DIR,
            delete=False,
        ) as file:
            temp_path = Path(file.name)
            json.dump(sorted(sold), file, indent=2)

        os.replace(temp_path, SOLD_FILE)

    finally:
        if temp_path and temp_path.exists():
            temp_path.unlink()


def mark_sold(pid):
    with lock:
        sold = load_sold()
        sold.add(pid)
        save_sold(sold)


# --------------------------------------------------
# PAINTING MANAGEMENT
# --------------------------------------------------

def load_paintings():
    try:
        with PAINTINGS_FILE.open("r", encoding="utf-8") as file:
            items = json.load(file)

    except (OSError, json.JSONDecodeError) as exc:
        app.logger.error("Could not load paintings: %s", exc)
        raise RuntimeError("Painting inventory could not be loaded.") from exc

    if not isinstance(items, list):
        raise RuntimeError("paintings.json must contain a list.")

    sold = load_sold()

    for painting in items:
        if not isinstance(painting, dict):
            raise RuntimeError("Invalid painting entry.")

        required = ("id", "title", "size", "medium", "price", "image")

        if any(not painting.get(field) for field in required):
            raise RuntimeError("A painting is missing required information.")

        painting["sold"] = painting["id"] in sold

    return items


def get_painting(pid):
    if not isinstance(pid, str) or not pid:
        abort(404)

    paintings = load_paintings()

    return next(
        (painting for painting in paintings if painting["id"] == pid),
        None,
    )


def get_price(price):
    try:
        amount = Decimal(str(price))

        if not amount.is_finite() or amount <= 0:
            raise ValueError("Invalid painting price.")

        if amount != amount.quantize(Decimal("0.01")):
            raise ValueError("Painting prices cannot have more than two decimals.")

        return int(amount * 100)

    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Invalid painting price.") from exc


# --------------------------------------------------
# TEMPLATE CONTEXT
# --------------------------------------------------

@app.context_processor
def inject():
    return {
        "site": SITE,
        "symbol": SYMBOLS[CURRENCY],
    }


# --------------------------------------------------
# HOME PAGE
# --------------------------------------------------

@app.get("/")
def index():
    return render_template(
        "index.html",
        paintings=load_paintings(),
    )


# --------------------------------------------------
# PURCHASE
# --------------------------------------------------

@app.post("/buy/<pid>")
def buy(pid):
    if not stripe.api_key:
        app.logger.error("STRIPE_SECRET_KEY is not configured.")

        return render_template(
            "message.html",
            title="Shop temporarily unavailable",
            text="Please try again later.",
        ), 503

    if not WEBHOOK_SECRET:
        app.logger.error("STRIPE_WEBHOOK_SECRET is not configured.")

        return render_template(
            "message.html",
            title="Shop temporarily unavailable",
            text="Please try again later.",
        ), 503

    with lock:
        painting = get_painting(pid)

        if painting is None:
            abort(404)

        if painting["sold"]:
            return render_template(
                "message.html",
                title="This one has found a home",
                text="Someone already purchased this painting.",
            ), 409

        try:
            amount = get_price(painting["price"])

            base = request.url_root.rstrip("/")

            product = {
                "name": painting["title"],
                "description": (
                    f'{painting["size"]}, {painting["medium"]}'
                ),
            }

            if base.startswith("https://"):
                product["images"] = [
                    base + url_for(
                        "static",
                        filename="paintings/" + painting["image"],
                    )
                ]

            session = stripe.checkout.Session.create(
                mode="payment",

                line_items=[
                    {
                        "quantity": 1,
                        "price_data": {
                            "currency": CURRENCY,
                            "unit_amount": amount,
                            "product_data": product,
                        },
                    }
                ],

                shipping_address_collection={
                    "allowed_countries": SHIP_TO,
                },

                metadata={
                    "painting_id": pid,
                },

                success_url=(
                    base + url_for("thanks")
                    + "?session_id={CHECKOUT_SESSION_ID}"
                ),

                cancel_url=base + url_for("index"),

                idempotency_key=f"painting-checkout-{pid}",
            )

        except (ValueError, stripe.StripeError):
            app.logger.exception("Stripe checkout failed.")

            return render_template(
                "message.html",
                title="Payment didn't start",
                text=(
                    "Something went wrong connecting to the payment "
                    "page. Please try again."
                ),
            ), 502

        except Exception:
            app.logger.exception("Unexpected checkout error.")

            return render_template(
                "message.html",
                title="Payment didn't start",
                text="Please try again later.",
            ), 500

    return redirect(session.url, code=303)


# --------------------------------------------------
# SUCCESS PAGE
# --------------------------------------------------

@app.get("/thanks")
def thanks():
    return render_template(
        "message.html",
        title="Thank you",
        text=(
            "Thank you for your order! Your payment is being "
            "processed. You'll receive confirmation by email "
            "once your payment has been verified."
        ),
    )


# --------------------------------------------------
# STRIPE WEBHOOK
# --------------------------------------------------

@app.post("/webhook")
def webhook():
    if not WEBHOOK_SECRET:
        app.logger.error("Webhook secret is not configured.")
        abort(503)

    signature = request.headers.get("Stripe-Signature", "")

    try:
        event = stripe.Webhook.construct_event(
            request.data,
            signature,
            WEBHOOK_SECRET,
        )

    except (ValueError, stripe.SignatureVerificationError):
        app.logger.warning("Invalid Stripe webhook received.")
        abort(400)

    if event["type"] == "checkout.session.completed":
        session = event["data"]["object"]

        if session.get("payment_status") == "paid":
            metadata = session.get("metadata") or {}
            painting_id = metadata.get("painting_id")

            if not painting_id:
                app.logger.error(
                    "Paid checkout session missing painting ID."
                )
                abort(400)

            try:
                painting = get_painting(painting_id)

                if painting is None:
                    app.logger.error(
                        "Unknown painting ID in webhook: %s",
                        painting_id,
                    )
                    abort(400)

                mark_sold(painting_id)

            except RuntimeError:
                app.logger.exception("Could not update sold inventory.")
                abort(500)

    return "", 200


# --------------------------------------------------
# APPLICATION START
# --------------------------------------------------

if __name__ == "__main__":
    app.run(
        host="127.0.0.1",
        port=int(os.environ.get("PORT", 5000)),
        debug=False,
    )