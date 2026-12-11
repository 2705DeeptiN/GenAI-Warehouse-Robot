import hashlib
import json
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import KnowledgeDocument, Warehouse, WarehousePolicy
from app.schemas import PolicyCreate, PolicyUpdate


DEFAULT_POLICIES = [
    {
        "policy_key": "safety-restricted-cells",
        "title": "Safety and restricted cells",
        "category": "safety",
        "content": "Robots must not enter blocked, restricted, or emergency-response cells. A destination or movement segment that is blocked is not eligible for a plan. Simulator-confirmed state is authoritative.",
        "metadata": {"scope": "all robots", "owner": "warehouse-safety"},
    },
    {
        "policy_key": "battery-minimum-operation",
        "title": "Battery minimum and reserve",
        "category": "battery",
        "content": "A robot at or below 10 percent battery must not start or continue delivery without a charging recovery. Route it to the nearest reachable available approved charging station. The simulator recharges it to the warehouse charge target, removes the completed charge stop, then revalidates the remaining mission. Battery values and the charge target come from live warehouse state.",
        "metadata": {"minimum_start_percent": 10, "preferred_reserve_percent": 20, "charge_target_from_live_warehouse": True},
    },
    {
        "policy_key": "priority-urgent-deliveries",
        "title": "Priority handling",
        "category": "priority",
        "content": "Urgent or critical deliveries receive priority 10 unless an operator explicitly supplies another priority. Priority does not override safety, battery, capacity, or blocked-cell restrictions.",
        "metadata": {"urgent_priority": 10, "safety_overrides_priority": True},
    },
    {
        "policy_key": "robot-capabilities",
        "title": "Robot capability limits",
        "category": "robot_capabilities",
        "content": "A robot may carry a package only when its current load is below carrying capacity and the package weight is supported by the robot capability record. Use only robots present in live authoritative state; never invent a robot.",
        "metadata": {"requires_live_robot_record": True},
    },
    {
        "policy_key": "approved-charging-stations",
        "title": "Charging station rules",
        "category": "charging",
        "content": "Robots may charge only at an approved charging station whose live status is available and whose available slot count is positive. Charging station availability is operational state, not a static policy fact.",
        "metadata": {"requires_available_slot": True},
    },
    {
        "policy_key": "operational-restrictions",
        "title": "Operational restrictions",
        "category": "operational_restriction",
        "content": "Plans are advisory and are never executed by the planner. Only simulator-confirmed pickup, movement, destination arrival, and successful dropoff can change mission execution state. Route feasibility is unverified until a future path planner confirms it.",
        "metadata": {"planner_executes_actions": False, "a_star_available": False},
    },
]


class RAGError(Exception):
    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class _FallbackIndexFlatIP:
    """Offline-only exact inner-product index for deterministic tests."""

    def __init__(self, dimension: int):
        self.dimension = dimension
        self.vectors = None

    def add(self, vectors):
        self.vectors = vectors.copy()

    def search(self, queries, top_k: int):
        import numpy as np

        if self.vectors is None:
            return self._empty_result(queries.shape[0], top_k)
        scores = queries @ self.vectors.T
        order = scores.argsort(axis=1)[:, ::-1]
        order = order[:, :top_k]
        selected = np.take_along_axis(scores, order, axis=1)
        return selected, order

    @staticmethod
    def _empty_result(rows: int, top_k: int):
        import numpy as np

        return np.full((rows, top_k), -1.0, dtype="float32"), np.full(
            (rows, top_k), -1, dtype="int64"
        )


class _FallbackFaiss:
    IndexFlatIP = _FallbackIndexFlatIP

    @staticmethod
    def write_index(_index, path: str) -> None:
        Path(path).write_text("offline test index\n", encoding="utf-8")


class WarehouseRAG:
    """Policy metadata lives in SQLite; embeddings live in a normalized IP index."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._model = None
        self._faiss = None
        self._np = None
        self._index = None
        self._indexed_entries: list[dict[str, Any]] = []
        self._indexed_warehouse_id: str | None = None
        self._index_version = 0

    @property
    def index_version(self) -> int:
        return self._index_version

    def _load_backend(self) -> None:
        if self._faiss is not None:
            return
        try:
            import faiss
            import numpy as np
        except ImportError as exc:
            if self.settings.planner_mode != "test":
                raise RAGError(
                    "FAISS and NumPy are required for real warehouse retrieval", 503
                ) from exc
            try:
                import numpy as np
            except ImportError as numpy_exc:
                raise RAGError("NumPy is required for warehouse retrieval") from numpy_exc
            self._faiss = _FallbackFaiss
        else:
            self._faiss = faiss
        self._np = np

    def _load_model(self) -> None:
        if self.settings.planner_mode == "test":
            return
        if self._model is not None:
            return
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as exc:
            raise RAGError("sentence-transformers is required in real planner mode", 503) from exc
        self._model = SentenceTransformer(self.settings.rag_model_name)

    def _embed(self, texts: list[str]):
        self._load_backend()
        if self.settings.planner_mode == "test":
            vectors = []
            for text in texts:
                values = [0.0] * 256
                for token in text.lower().split():
                    digest = hashlib.sha256(token.encode("utf-8")).digest()
                    index = int.from_bytes(digest[:2], "big") % len(values)
                    values[index] += 1.0
                vector_norm = sum(value * value for value in values) ** 0.5 or 1.0
                vectors.append([value / vector_norm for value in values])
            return self._np.asarray(vectors, dtype="float32")
        self._load_model()
        # all-MiniLM-L6-v2 returns unit-length vectors for inner-product search.
        return self._model.encode(
            texts,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        ).astype("float32")

    def _invalidate(self) -> None:
        self._index = None
        self._indexed_entries = []
        self._indexed_warehouse_id = None

    def _require_warehouse(self, db: Session, warehouse_id: str) -> Warehouse:
        warehouse = db.get(Warehouse, warehouse_id)
        if not warehouse:
            raise RAGError(f"Warehouse {warehouse_id} was not found", 404)
        return warehouse

    def ensure_default_policies(self, db: Session, warehouse_id: str) -> None:
        warehouse = self._require_warehouse(db, warehouse_id)
        changed = False
        for default in DEFAULT_POLICIES:
            content = default["content"]
            metadata = dict(default["metadata"])
            if default["policy_key"] == "battery-minimum-operation":
                target = f"{warehouse.charge_target_percent:.0f}"
                content = content.replace("the warehouse charge target", f"the warehouse charge target of {target} percent")
                metadata["charge_target_percent"] = warehouse.charge_target_percent
            policy = db.scalar(
                select(WarehousePolicy).where(
                    WarehousePolicy.warehouse_id == warehouse_id,
                    WarehousePolicy.policy_key == default["policy_key"],
                )
            )
            if not policy:
                db.add(
                    WarehousePolicy(
                        warehouse_id=warehouse_id,
                        policy_key=default["policy_key"],
                        title=default["title"],
                        category=default["category"],
                        content=content,
                        version=1,
                        metadata_json=json.dumps(metadata, sort_keys=True),
                    )
                )
                changed = True
            elif policy.version == 1 and policy.policy_key == "battery-minimum-operation":
                if policy.content != content or json.loads(policy.metadata_json) != metadata:
                    policy.content = content
                    policy.metadata_json = json.dumps(metadata, sort_keys=True)
                    changed = True
        if changed:
            db.commit()
            self._invalidate()

    def create_policy(self, db: Session, warehouse_id: str, payload: PolicyCreate) -> WarehousePolicy:
        self._require_warehouse(db, warehouse_id)
        if db.scalar(
            select(WarehousePolicy).where(
                WarehousePolicy.warehouse_id == warehouse_id,
                WarehousePolicy.policy_key == payload.policy_key,
            )
        ):
            raise RAGError(f"Policy key {payload.policy_key!r} already exists")
        policy = WarehousePolicy(
            id=payload.policy_id or None,
            warehouse_id=warehouse_id,
            policy_key=payload.policy_key,
            title=payload.title,
            category=payload.category,
            content=payload.content,
            version=payload.version,
            metadata_json=json.dumps(payload.metadata, sort_keys=True),
            active=payload.active,
        )
        db.add(policy)
        db.commit()
        db.refresh(policy)
        self._invalidate()
        return policy

    def update_policy(
        self, db: Session, warehouse_id: str, policy_id: str, payload: PolicyUpdate
    ) -> WarehousePolicy:
        policy = db.get(WarehousePolicy, policy_id)
        if not policy or policy.warehouse_id != warehouse_id:
            raise RAGError(f"Policy {policy_id} was not found in this warehouse", 404)
        if payload.version is not None and payload.version <= policy.version:
            raise RAGError("Policy version must increase when a policy is updated")
        if payload.title is not None:
            policy.title = payload.title
        if payload.category is not None:
            policy.category = payload.category
        if payload.content is not None:
            policy.content = payload.content
        if payload.metadata is not None:
            policy.metadata_json = json.dumps(payload.metadata, sort_keys=True)
        if payload.active is not None:
            policy.active = payload.active
        policy.version = payload.version or policy.version + 1
        db.commit()
        db.refresh(policy)
        self._invalidate()
        return policy

    def list_policies(self, db: Session, warehouse_id: str) -> list[WarehousePolicy]:
        self.ensure_default_policies(db, warehouse_id)
        return list(
            db.scalars(
                select(WarehousePolicy)
                .where(WarehousePolicy.warehouse_id == warehouse_id)
                .order_by(WarehousePolicy.category, WarehousePolicy.policy_key)
            ).all()
        )

    def get_policy(self, db: Session, warehouse_id: str, policy_id: str) -> WarehousePolicy:
        policy = db.get(WarehousePolicy, policy_id)
        if not policy or policy.warehouse_id != warehouse_id:
            raise RAGError(f"Policy {policy_id} was not found in this warehouse")
        return policy

    def refresh_live_state(self, db: Session, warehouse_id: str, snapshot: dict[str, Any]) -> None:
        self._require_warehouse(db, warehouse_id)
        content = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
        document = db.scalar(
            select(KnowledgeDocument).where(
                KnowledgeDocument.warehouse_id == warehouse_id,
                KnowledgeDocument.document_key == "live_state",
            )
        )
        if document:
            document.title = f"Live warehouse state v{snapshot['warehouse']['state_version']}"
            document.content = content
            document.doc_type = "live_state"
        else:
            db.add(
                KnowledgeDocument(
                    warehouse_id=warehouse_id,
                    document_key="live_state",
                    doc_type="live_state",
                    title=f"Live warehouse state v{snapshot['warehouse']['state_version']}",
                    content=content,
                )
            )
        db.commit()
        self._invalidate()

    def _index_path(self, warehouse_id: str) -> Path:
        configured = Path(self.settings.rag_index_path)
        return configured.with_name(f"{configured.stem}-{warehouse_id}{configured.suffix}")

    def delete_warehouse_index(self, warehouse_id: str) -> None:
        if self._indexed_warehouse_id == warehouse_id:
            self._invalidate()
        self._index_path(warehouse_id).unlink(missing_ok=True)

    def _rebuild(self, db: Session, warehouse_id: str) -> None:
        self._load_backend()
        policies = list(
            db.scalars(
                select(WarehousePolicy)
                .where(WarehousePolicy.warehouse_id == warehouse_id, WarehousePolicy.active.is_(True))
                .order_by(WarehousePolicy.id)
            ).all()
        )
        live_state = db.scalar(
            select(KnowledgeDocument).where(
                KnowledgeDocument.warehouse_id == warehouse_id,
                KnowledgeDocument.document_key == "live_state",
            )
        )
        entries: list[dict[str, Any]] = []
        for policy in policies:
            entries.append(
                {
                    "document_id": policy.id,
                    "source_policy_id": policy.id,
                    "document_type": "policy",
                    "category": policy.category,
                    "title": policy.title,
                    "content": policy.content,
                    "version": policy.version,
                    "metadata": json.loads(policy.metadata_json),
                }
            )
        if live_state:
            live_payload = json.loads(live_state.content)
            entries.append(
                {
                    "document_id": live_state.id,
                    "source_policy_id": None,
                    "document_type": "live_state",
                    "category": "live_state",
                    "title": live_state.title,
                    "content": live_state.content,
                    "version": live_payload.get("warehouse", {}).get("state_version"),
                    "metadata": {"authoritative": True},
                }
            )
        if not entries:
            raise RAGError("No warehouse knowledge is available for retrieval")
        vectors = self._embed([entry["content"] for entry in entries])
        index = self._faiss.IndexFlatIP(vectors.shape[1])
        index.add(vectors)
        self._index = index
        self._indexed_entries = entries
        self._indexed_warehouse_id = warehouse_id
        self._index_version += 1
        index_path = self._index_path(warehouse_id)
        index_path.parent.mkdir(parents=True, exist_ok=True)
        self._faiss.write_index(index, str(index_path))

    def rebuild_index(self, db: Session, warehouse_id: str) -> dict[str, Any]:
        self.ensure_default_policies(db, warehouse_id)
        db.flush()
        self._rebuild(db, warehouse_id)
        return {
            "warehouse_id": warehouse_id,
            "index_version": self._index_version,
            "document_count": len(self._indexed_entries),
            "index_path": str(self._index_path(warehouse_id)),
        }

    def retrieve_with_status(
        self, db: Session, warehouse_id: str, query: str, top_k: int | None = None
    ) -> dict[str, Any]:
        self.ensure_default_policies(db, warehouse_id)
        db.flush()
        if self._indexed_warehouse_id != warehouse_id or self._index is None:
            try:
                self._rebuild(db, warehouse_id)
            except RAGError as exc:
                if "No warehouse knowledge" in exc.message:
                    return {
                        "status": "NO_KNOWLEDGE",
                        "index_version": self._index_version,
                        "top_k": top_k or self.settings.rag_top_k,
                        "candidates": [],
                        "results": [],
                    }
                raise
        query_vector = self._embed([query])
        limit = top_k or self.settings.rag_top_k
        scores, positions = self._index.search(query_vector, limit)
        candidates: list[dict[str, Any]] = []
        for score, position in zip(scores[0], positions[0]):
            if position < 0 or position >= len(self._indexed_entries):
                continue
            entry = dict(self._indexed_entries[position])
            entry["score"] = float(score)
            candidates.append(entry)
        results = [entry for entry in candidates if entry["score"] >= self.settings.rag_min_score]
        status = "MATCHED" if results else "NO_RELEVANT_RESULTS"
        if not candidates:
            status = "NO_KNOWLEDGE"
        return {
            "status": status,
            "index_version": self._index_version,
            "top_k": limit,
            "candidates": candidates,
            "results": results,
        }

    def retrieve(
        self, db: Session, warehouse_id: str, query: str, top_k: int | None = None
    ) -> list[dict[str, Any]]:
        """Compatibility helper returning only relevant results."""
        return self.retrieve_with_status(db, warehouse_id, query, top_k)["results"]
