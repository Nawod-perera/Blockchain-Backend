import hashlib, json, time
from dataclasses import dataclass, field
from models import db, BlockModel, BatchModel, PendingTransferModel, User

@dataclass(frozen=True)
class LedgerBlock:
    number: int
    timestamp: float
    events: list
    prev_hash: str
    hash: str = field(default="", compare=False)

    def compute_hash(self) -> str:
        encoded = json.dumps({
            "number": self.number,
            "timestamp": self.timestamp,
            "events": self.events,
            "prev_hash": self.prev_hash
        }, sort_keys=True)
        return hashlib.sha256(encoded.encode()).hexdigest()

    def __post_init__(self):
        if not self.hash:
            object.__setattr__(self, "hash", self.compute_hash())


class Ledger:
    def __init__(self, use_database=True):
        self.use_database = use_database
        self.unconfirmed_events = []

        self.chain = self._load_from_db() if self.use_database else []

        if not self.chain:
            genesis = self._build_genesis()
            self.chain.append(genesis)
            if self.use_database:
                self._store_block(genesis)
        elif not self._validate_chain():
            raise Exception("Chain validation failed: Tampering suspected.")

    def _build_genesis(self):
        return LedgerBlock(
            number=0,
            timestamp=time.time(),
            events=[{"note": "Genesis"}],
            prev_hash="0",
            hash=""
        )

    def _get_last_block(self):
        return self.chain[-1]

    def _store_block(self, block: LedgerBlock):
        entry = BlockModel(
            index=block.number,
            timestamp=str(block.timestamp),
            transactions=json.dumps(block.events),
            previous_hash=block.prev_hash,
            hash=block.hash
        )
        db.session.add(entry)
        db.session.commit()

    def _load_from_db(self):
        records = BlockModel.query.order_by(BlockModel.index.asc()).all()
        return [
            LedgerBlock(
                number=b.index,
                timestamp=float(b.timestamp),
                events=json.loads(b.transactions or "[]"),
                prev_hash=b.previous_hash,
                hash=b.hash
            ) for b in records
        ]

    def _validate_chain(self):
        for i in range(1, len(self.chain)):
            curr, prev = self.chain[i], self.chain[i - 1]
            if curr.hash != curr.compute_hash() or curr.prev_hash != prev.hash:
                return False
        return True

    def record_event(self, event_data):
        if isinstance(event_data, dict):
            event_data = [event_data]
        latest = self._get_last_block()
        new_block = LedgerBlock(
            number=len(self.chain),
            timestamp=time.time(),
            events=event_data,
            prev_hash=latest.hash
        )
        self.chain.append(new_block)
        if self.use_database:
            self._store_block(new_block)


    def register_batch(self, batch_id, owner_email, meta=None):
        meta = meta or {}
        tx = {
            "batch_id": batch_id,
            "action": "registered",
            "owner_email": owner_email,
            "details": meta,
            "timestamp": time.time()
        }
        self.record_event(tx)

        new_batch = BatchModel(
            batch_id=batch_id,
            product_name=meta.get("product", "Unknown"),
            current_owner_email=owner_email,
            status="Created"
        )
        db.session.add(new_batch)
        db.session.commit()
        return tx

    def initiate_handover(self, batch_id, sender, receiver):
        tx = {
            "batch_id": batch_id,
            "from": sender,
            "to": receiver,
            "status": "pending",
            "action": "handover_request",
            "timestamp": time.time()
        }
        db.session.add(PendingTransferModel(
            batch_id=batch_id,
            sender_email=sender,
            receiver_email=receiver,
            timestamp=tx["timestamp"],
            status="pending"
        ))
        db.session.commit()
        return tx

    def complete_handover(self, batch_id, receiver, conditions):
        pending = PendingTransferModel.query.filter_by(
            batch_id=batch_id,
            receiver_email=receiver,
            status="pending"
        ).first()
        if not pending:
            return None

        tx = {
            "batch_id": batch_id,
            "from": pending.sender_email,
            "to": pending.receiver_email,
            "owner_email": receiver,
            "conditions": conditions,
            "status": "accepted",
            "action": "handover_completed",
            "timestamp": time.time()
        }

        self.record_event(tx)

        pending.status = "accepted"
        pending.conditions = json.dumps(conditions)
        db.session.commit()

        batch = BatchModel.query.filter_by(batch_id=batch_id).first()
        if batch:
            batch.current_owner_email = receiver
            user = User.query.filter_by(email=receiver).first()
            batch.status = "Delivered" if user and user.role.lower() in ["retailer", "distributor"] else "In Transit"
            db.session.commit()

        tx["owner"] = receiver
        return tx

    def update_conditions(self, batch_id, conditions):
        batch = BatchModel.query.filter_by(batch_id=batch_id).first()
        if not batch:
            return None
        tx = {
            "batch_id": batch_id,
            "owner_email": batch.current_owner_email,
            "action": "condition_updated",
            "conditions": conditions,
            "timestamp": time.time()
        }
        self.record_event(tx)
        return tx

    def get_batch_timeline(self, batch_id):
        history = []
        for blk in self.chain:
            for evt in blk.events:
                if evt.get("batch_id") == batch_id:
                    history.append(evt)
        return history
