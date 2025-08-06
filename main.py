from flask import Flask, request, jsonify, Response
from flask_cors import CORS
from flask_jwt_extended import (
    JWTManager, create_access_token, jwt_required,
    get_jwt_identity, get_jwt
)
from werkzeug.security import generate_password_hash, check_password_hash
from sqlalchemy import or_

import datetime, json, time, plotly.graph_objs as go, plotly
from functools import wraps

from models import db, User, BlockModel, TransactionModel, PendingTransferModel, BatchModel
from blockchain import Ledger

app = Flask(__name__)

# Configuration Section
CORS(app, supports_credentials=True, resources={r"/*": {"origins": "http://localhost:5173"}})
app.config.update({
    "JWT_SECRET_KEY": "supersecretkey123",
    "SQLALCHEMY_DATABASE_URI": "sqlite:///supplychain.db",
    "SQLALCHEMY_TRACK_MODIFICATIONS": False,
    "JWT_ACCESS_TOKEN_EXPIRES": datetime.timedelta(hours=1)
})

# Init
jwt = JWTManager(app)
db.init_app(app)

# Blockchain Instance
with app.app_context():
    db.create_all()
    chain = Ledger()

# Post-request CORS headers
@app.after_request
def add_cors_headers(response):
    response.headers.add("Access-Control-Allow-Headers", "Content-Type,Authorization")
    response.headers.add("Access-Control-Allow-Methods", "GET,POST,PUT,DELETE,OPTIONS")
    return response

# Decorator for role-based access control
def restrict_roles(roles):
    def wrapper(fn):
        @wraps(fn)
        @jwt_required()
        def decorated(*args, **kwargs):
            user_role = get_jwt().get("role")
            if user_role not in roles:
                return jsonify({"error": "Access restricted"}), 403
            return fn(*args, **kwargs)
        return decorated
    return wrapper

@app.route("/")
def index():
    return "Blockchain-Powered Food Supply Chain API"

@app.route("/chain", methods=["GET"])
def show_chain():
    data = [{
        "index": blk.index,
        "timestamp": datetime.datetime.fromtimestamp(blk.timestamp).strftime("%Y-%m-%d %H:%M:%S"),
        "transactions": blk.transactions,
        "previous_hash": blk.previous_hash,
        "hash": blk.hash
    } for blk in chain.chain]
    return jsonify({"length": len(data), "chain": data})

@app.route("/add_transaction", methods=["POST"])
@jwt_required()
def submit_transaction():
    tx = request.get_json()
    required = ["batch_id", "product", "owner_email", "location", "temperature", "humidity", "transport"]
    for f in required:
        if f not in tx:
            return f"Missing {f}", 400

    user_email = get_jwt_identity()
    role = get_jwt().get("role")

    existing = TransactionModel.query.filter_by(batch_id=tx['batch_id']).first()
    if not existing:
        if role.lower() != "farmer":
            return jsonify({"error": "Only Farmers can create a batch."}), 403

        chain.register_batch(
            batch_id=tx['batch_id'],
            owner_email=user_email,
            details={
                "product": tx["product"],
                "location": tx["location"],
                "temperature": tx["temperature"],
                "humidity": tx["humidity"],
                "transport": tx["transport"]
            }
        )
    elif role.lower() not in ["distributor", "retailer"]:
        return jsonify({"error": "Only Distributors or Retailers can add transactions to an existing batch."}), 403

    tx['timestamp'] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    tx['owner'] = tx.pop('owner_email')

    record = TransactionModel(**tx)
    db.session.add(record)
    db.session.commit()
    return jsonify({"message": "Transaction saved successfully.", "role": role})

@app.route("/register", methods=["POST"])
def signup():
    payload = request.get_json()
    required = ["name", "role", "email", "password"]
    for f in required:
        if f not in payload:
            return f"Missing {f}", 400

    if User.query.filter_by(email=payload['email']).first():
        return "Email already exists", 400

    encrypted_pw = generate_password_hash(payload['password'], method='pbkdf2:sha256')

    role = payload['role'].lower()
    new_user = User(
        name=payload['name'],
        role=payload['role'],
        email=payload['email'],
        password=encrypted_pw
    )
    db.session.add(new_user)
    db.session.commit()
    return jsonify({"message": "Account created."})

@app.route("/login", methods=["POST"])
def login_user():
    data = request.get_json()
    person = User.query.filter_by(email=data.get("email")).first()
    if not person or not check_password_hash(person.password, data.get("password")):
        return "Invalid credentials", 401

    token = create_access_token(
        identity=person.email,
        additional_claims={"role": person.role, "name": person.name}
    )
    return jsonify({
        "message": "Logged in successfully",
        "access_token": token,
        "role": person.role,
        "name": person.name,
        "email": person.email
    })

@app.route("/secure_test", methods=["GET"])
@jwt_required()
def test_auth():
    email = get_jwt_identity()
    role = get_jwt().get("role")
    return jsonify({"email": email, "role": role})


@app.route("/transfer_request", methods=["POST"])
@jwt_required()
def create_transfer_request():
    data = request.get_json()
    required = ["batch_id", "from_email", "to_email"]
    for f in required:
        if f not in data:
            return jsonify({"error": f"Missing field: {f}"}), 400

    sender = get_jwt_identity()
    sender_role = get_jwt().get("role")

    if sender != data["from_email"]:
        return jsonify({"error": "You must initiate transfer from your own account"}), 403

    # Optional validation: only Farmer can initiate first-time transfer
    previous = chain.get_batch_timeline(data["batch_id"])
    if not previous and sender_role.lower() != "farmer":
        return jsonify({"error": "Only farmers can initiate new transfers"}), 403

    # Save transfer request
    tx = chain.initiate_handover(
        batch_id=data["batch_id"],
        sender=data["from_email"],
        receiver=data["to_email"]
    )

    return jsonify({"message": "Transfer initiated", "transaction": tx}), 201


@app.route("/approve_transfer/<int:transfer_id>", methods=["POST"])
@jwt_required()
def approve_transfer(transfer_id):
    user_email = get_jwt_identity()
    transfer = PendingTransferModel.query.get(transfer_id)

    if not transfer or transfer.receiver_email != user_email:
        return jsonify({"error": "Unauthorized or missing transfer"}), 403

    details = request.get_json() or {}
    batch = BatchModel.query.filter_by(batch_id=transfer.batch_id).first()

    if not batch:
        return jsonify({"error": "Batch not found"}), 404

    if batch.status == "Distributed":
        return jsonify({"error": "Blockchain already closed for this product"}), 400

    # Log transfer on-chain
    ledger = Ledger()
    tx_data = ledger.complete_handover(
        batch_id=transfer.batch_id,
        receiver=user_email,
        conditions=details.get("conditions", {})
    )

    # Record the new transaction
    tx_log = TransactionModel(
        batch_id=batch.batch_id,
        product=batch.product_name,
        owner=user_email,
        location=details.get("location", "Unknown"),
        temperature=details.get("temperature", "N/A"),
        humidity=details.get("humidity", "N/A"),
        transport=details.get("transport", "N/A"),
        timestamp=datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    )

    db.session.add(tx_log)
    db.session.delete(transfer)
    db.session.commit()

    return jsonify({"message": "Transfer accepted and recorded", "transaction": tx_data})


@app.route("/pending_transfers", methods=["GET"])
@jwt_required()
def view_pending_transfers():
    recipient = get_jwt_identity()
    transfers = PendingTransferModel.query.filter_by(receiver_email=recipient, status="pending").all()

    result = [{
        "transfer_id": tr.id,
        "batch_id": tr.batch_id,
        "from": tr.sender_email,
        "to": tr.receiver_email,
        "status": tr.status,
        "timestamp": tr.timestamp
    } for tr in transfers]

    return jsonify({"pending_transfers": result})


@app.route("/my_transaction_count", methods=["GET"])
@jwt_required()
def transaction_count():
    user_email = get_jwt_identity()
    count = TransactionModel.query.filter_by(owner=user_email).count()
    return jsonify({"count": count})

@app.route("/my_pending_count", methods=["GET"])
@jwt_required()
def pending_transfer_count():
    user_email = get_jwt_identity()
    count = PendingTransferModel.query.filter_by(sender_email=user_email).count()
    return jsonify({"count": count})


@app.route("/dashboard_summary", methods=["GET"])
@jwt_required()
def dashboard_summary():
    stats = {
        "total_batches": BatchModel.query.count(),
        "pending": BatchModel.query.filter(BatchModel.status.in_(["Created", "In Transit"])).count(),
        "delivered": BatchModel.query.filter_by(status="Delivered").count(),
        "rejected": BatchModel.query.filter_by(status="Rejected").count()
    }
    return jsonify(stats)


@app.route("/batch_timeline/<batch_id>", methods=["GET"])
@jwt_required()
def batch_timeline(batch_id):
    chain = Ledger.get_batch_history(batch_id)
    if not chain:
        return jsonify({"message": "No data found"}), 404
    return jsonify({"batch_id": batch_id, "timeline": chain})


@app.route("/my_activity", methods=["GET"])
@jwt_required()
def my_activity():
    email = get_jwt_identity()
    txs = TransactionModel.query.filter_by(owner=email).order_by(TransactionModel.timestamp.desc()).all()
    response = []

    for tx in txs:
        batch = BatchModel.query.filter_by(batch_id=tx.batch_id).first()
        response.append({
            "batch_id": tx.batch_id,
            "product": tx.product,
            "to": tx.owner,
            "date": tx.timestamp,
            "status": batch.status if batch else "Unknown"
        })
    return jsonify({"transactions": response})


@app.route("/visualize/<batch_id>", methods=["GET"])
def visualize_data(batch_id):
    timestamps, temperatures, humidities = [], [], []

    for blk in chain.chain:
        tx = blk.transactions
        if isinstance(tx, dict) and tx.get("batch_id") == batch_id:
            try:
                timestamps.append(datetime.datetime.strptime(tx["timestamp"], "%Y-%m-%d %H:%M:%S"))
                temperatures.append(int(tx["temperature"].replace("°C", "")))
                humidities.append(int(tx["humidity"].replace("%", "")))
            except Exception:
                continue

    if not timestamps:
        return jsonify({"message": "No data for batch"}), 404

    fig = go.Figure()
    fig.add_trace(go.Scatter(x=timestamps, y=temperatures, name="Temperature (°C)", mode="lines+markers"))
    fig.add_trace(go.Scatter(x=timestamps, y=humidities, name="Humidity (%)", mode="lines+markers"))

    fig.update_layout(title=f"Batch {batch_id} Environmental Data", xaxis_title="Time", yaxis_title="Values")

    graph_json = json.dumps(fig, cls=plotly.utils.PlotlyJSONEncoder)
    return Response(graph_json, mimetype="application/json")


@app.route("/visualize_html/<batch_id>", methods=["GET"])
def render_plot_html(batch_id):
    import plotly.offline as pyo
    timestamps, temperatures, humidities = [], [], []

    for blk in chain.chain:
        tx = blk.transactions
        if isinstance(tx, dict) and tx.get("batch_id") == batch_id:
            try:
                timestamps.append(datetime.datetime.strptime(tx["timestamp"], "%Y-%m-%d %H:%M:%S"))
                temperatures.append(int(tx["temperature"].replace("°C", "")))
                humidities.append(int(tx["humidity"].replace("%", "")))
            except:
                continue

    if not timestamps:
        return "No chart data available.", 404

    fig = go.Figure()
    fig.add_trace(go.Scatter(x=timestamps, y=temperatures, name="Temperature (°C)", mode="lines+markers"))
    fig.add_trace(go.Scatter(x=timestamps, y=humidities, name="Humidity (%)", mode="lines+markers"))
    fig.update_layout(title=f"Batch {batch_id} Visualization")

    return pyo.plot(fig, output_type="div")


if __name__ == "__main__":
    with app.app_context():
        db.create_all()
    app.run(debug=True)
