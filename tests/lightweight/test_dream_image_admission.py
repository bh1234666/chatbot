"""Image source events should wait for OCR capacity without mutating the source."""
from types import SimpleNamespace

from backend.control import ControlServices
from backend.domain import Store, utc_now
from backend.standard import StandardServices


def test_automatic_images_wait_for_ocr_and_recover_once(tmp_path):
    store = Store(tmp_path / "data", "admission", "isolated")
    control = ControlServices(store)
    actor, _ = store.exchange(store.bootstrap("isolated", True)["credential"], store.deployment_id)
    standard = StandardServices(store, defer_worker=True)
    model = SimpleNamespace(configured=False)
    standard.bind_artifact_content(SimpleNamespace(dependencies={"model_ocr": model}), control)
    image = "dream.file-searchability"

    def jobs():
        with store.connect() as db:
            return db.execute("SELECT maintenance_id,next_eligible_at FROM maintenance_work WHERE definition_id=?",
                              (image,)).fetchall()

    try:
        control.put_artifact(actor, b"test content", "sample.png", "image/png")
        standard._admit_artifact_index_changes()
        assert not jobs()
        with store.connect() as db:
            assert not db.execute("SELECT 1 FROM maintenance_candidates WHERE definition_id=?", (image,)).fetchone()
            assert db.execute("SELECT 1 FROM maintenance_work WHERE definition_id='dream.file-metadata-index'").fetchone()
        model.configured = True
        standard._admit_artifact_index_changes()
        job, = jobs()
        model.configured = False
        standard._admit_artifact_index_changes()
        deferred, = jobs()
        assert deferred[0] == job[0] and deferred[1] > utc_now()
        model.configured = True
        standard._admit_artifact_index_changes()
        restored, = jobs()
        assert restored[0] == job[0] and restored[1] <= utc_now()
        with store.connect() as db:
            assert not db.execute("SELECT 1 FROM resource_grants WHERE capability='artifact.inspect'").fetchone()
    finally:
        standard.close()
