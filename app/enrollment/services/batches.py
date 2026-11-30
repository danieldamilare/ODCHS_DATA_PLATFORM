from app import db
from app.enrollment.models import Form, Batch, FormStatus, BatchStatus
from flask import current_app
from app.enrollment.utils import compute_hash, is_image_extension
from app.enrollment.dataloader import get_loader
from app.enrollment.tasks import extract_for_processing, start_id_card_generate_job
from app.enrollment.keys import EnrollmentKeys, EnrollmentIdCardKeys
from werkzeug.datastructures import FileStorage
from app import kv
from stat import S_IFREG
import sqlalchemy as sa
from typing import Optional, Literal, Dict
from dataclasses import dataclass
import uuid
import os
import zipfile
from datetime import datetime
from stream_zip import stream_zip, ZIP_32
from collections.abc import Iterable
from pathlib import Path
from app.enrollment.extractors import extractors


@dataclass
class BatchJobResult:
    status: Literal[
        "created", "duplicate", "save_failed", "invalid_file", "unsupported_format"
    ]
    batch: Optional[Batch] = None


@dataclass
class BatchDownloadResult:
    status: Literal["404", "invalid", "success"]
    msg: Optional[str]
    generator: Optional[Iterable[bytes]] = None
    filename: Optional[str] = None


@dataclass
class BatchIdCardJobResult:
    status: Literal["invalid", "started", "no_idcard"]
    msg: Optional[str] = None


@dataclass
class BatchIdCardDownloadResult:
    status: Literal["invalid", "no_job", "success"]
    msg: Optional[str] = None
    generator: Optional[Iterable[bytes]] = None
    filename: Optional[str] = None


class BatchServices:

    def create_job(
        self, lga_no, ward_no, facility_no, file: FileStorage, name
    ) -> BatchJobResult:
        if not file or not file.filename:
            return BatchJobResult(status="invalid_file")

        ext = Path(file.filename).suffix.lower()
        if not extractors.is_supported(file.filename):
            return BatchJobResult(status="unsupported_format")

        loader = get_loader()
        file_hash = compute_hash(file)
        batch = db.session.scalar(sa.select(Batch).where(Batch.zip_hash == file_hash))

        if batch:
            return BatchJobResult(status="duplicate", batch=batch)

        batch_id = str(uuid.uuid4())
        form_base_folder = current_app.config["FORM_PATH"]
        os.makedirs(form_base_folder, exist_ok=True)

        file.seek(0)
        path = os.path.join(form_base_folder, f"{batch_id}{ext}")
        passport_path = os.path.join(current_app.config["PASSPORT_PATH"], batch_id)

        try:
            file.save(path)
            os.makedirs(passport_path, exist_ok=True)
        except OSError:
            return BatchJobResult(status="save_failed")

        batch = Batch(
            uuid=batch_id,
            status=BatchStatus.PROCESSING,
            lga_no=lga_no,
            state_code=loader.state_code,
            plan_id=loader.plan_id,
            ward_no=ward_no,
            name=name,
            facility_no=facility_no,
            zip_hash=file_hash,
            total=0,
        )

        db.session.add(batch)
        try:
            db.session.commit()
        except sa.exc.IntegrityError:
            db.session.rollback()
            if os.path.exists(path):
                os.remove(path)
            existing = db.session.scalar(
                sa.select(Batch).where(Batch.zip_hash == file_hash)
            )
            return BatchJobResult(status="duplicate", batch=existing)

        kv.hset(
            EnrollmentKeys.get_job_key(batch.uuid),
            mapping={
                "status": "extracting",
                "total": 0,
                "done": 0,
                "remaining": 0,
            },
        )
        extract_for_processing.delay(path, batch_id)
        return BatchJobResult(status="created", batch=batch)

    def get_breakdown_stat(self, batch_id: str) -> Dict:
        batch: Optional[Batch] = db.session.scalar(
            sa.select(Batch).where(Batch.uuid == batch_id)
        )

        if not batch:
            return {}

        summary = {
            (status.value if hasattr(status, "value") else str(status).lower()): 0
            for status in FormStatus
        }

        summary_stmt = (
            sa.select(Form.status, sa.func.count(Form.id))
            .where(Form.batch_id == batch.id)
            .group_by(Form.status)
        )

        results = db.session.execute(summary_stmt).all()

        for status, count in results:
            key = status.value if hasattr(status, "value") else str(status).lower()
            summary[key] = count

        current_resp = batch.to_dict()
        current_resp["summary"] = summary
        return current_resp

    def get(self, batch_id) -> Optional[Batch]:
        batch: Optional[Batch] = db.session.scalar(
            sa.select(Batch).where(Batch.uuid == batch_id)
        )
        return batch

    def download_forms(
        self, batch_id: str, status: Optional[str] = None
    ) -> BatchDownloadResult:
        batch = self.get(batch_id)
        if not batch:
            return BatchDownloadResult("404", "No batch exists with the given id")
        select_stmt = sa.select(Form).where(Form.batch_id == batch.id)
        if status:
            try:
                select_stmt = select_stmt.where(Form.status == FormStatus(status))
            except ValueError:
                return BatchDownloadResult(
                    "invalid", msg=f"Invalid status filter: {status}"
                )

        result = db.session.scalars(select_stmt).all()
        if not result:
            return BatchDownloadResult("404", msg="No forms in the given batch")

        forms = []
        for form in result:
            forms.append(
                (
                    form.uuid,
                    form.firstname,
                    form.othername,
                    form.surname,
                    form.img_path,
                    form.sequence,
                )
            )

        def yield_files():
            for form_uuid, firstname, othername, surname, img_path, sequence in forms:
                if not img_path or not os.path.exists(img_path):
                    continue  # should be impossible but defensive programming
                file_name = firstname or ""
                if othername:
                    file_name += ("_" if file_name else "") + othername
                if surname:
                    file_name += ("_" if file_name else "") + surname
                if not file_name:
                    file_name = form_uuid
                file_name += f"_{sequence}"
                file_name += os.path.splitext(img_path)[1]
                modified_at = datetime.now()
                mode = S_IFREG | 0o666

                def read_file_chunks(img_path=img_path):
                    with open(img_path, "rb") as f:
                        while chunk := f.read(65536):
                            yield chunk

                yield (file_name, modified_at, mode, ZIP_32, read_file_chunks())

        stream_generator = stream_zip(yield_files())
        return BatchDownloadResult(
            "success", generator=stream_generator, msg="", filename=f"{batch_id}.zip"
        )

    def start_id_card_generation(self, batch_id) -> BatchIdCardJobResult:
        batch = db.session.scalar(sa.select(Batch).where(Batch.uuid == batch_id))
        if not batch:
            return BatchIdCardJobResult("invalid", "No batch with the given id")
        forms = db.session.scalars(
            sa.select(Form).where(
                Form.batch_id == batch.id,
                Form.status == FormStatus.ENROLLED,
                Form.enrollee_number.isnot(None),
            )
        ).all()

        if not forms:
            return BatchIdCardJobResult(
                "no_idcard",
                "There are no ID card to generate for this batch, this can be because no form has been enroll, or all have already existed.",
            )
        kv_status_key = EnrollmentIdCardKeys.get_job_key(batch_id)
        if kv.exists(kv_status_key):
            return BatchIdCardJobResult(
                "started", "Id Card generation job has already started for this batch"
            )

        kv.delete(kv_status_key)
        kv.hset(kv_status_key, "status", "started")
        start_id_card_generate_job.delay(batch_id)
        return BatchIdCardJobResult("started", "Id Card generation started")

    def id_card_download(self, batch_id):
        batch = self.get(batch_id)
        if not batch:
            return BatchIdCardDownloadResult(
                "invalid", "No Batch exists with the given id"
            )
        kv_batch_id_name = EnrollmentIdCardKeys.get_download_paths(batch_id)
        kv_batch_id_status = EnrollmentIdCardKeys.get_job_key(batch_id)
        if (
            kv.exists(kv_batch_id_name) != 1
            or (kv.hget(kv_batch_id_status, "status") or "").lower() != "done"
        ):
            return BatchIdCardDownloadResult(
                "no_job",
                "No Id download job has started for this batch. Please go to the batch and click download ID cards",
            )
        batch_dict = batch.to_dict()
        loader = get_loader()
        file_name = ""
        if f := batch_dict["lga_no"]:
            file_name += loader.reverse_lga.get(str(f), "")
        if f := batch_dict["ward_no"]:
            file_name += "_" if file_name else ""
            file_name += loader.reverse_ward.get(str(f), "")
        if f := batch_dict["facility_no"]:
            file_name += "_" if file_name else ""
            file_name += loader.reverse_facility.get(str(f), "")
        file_name += "_" if file_name else ""
        file_name += batch_dict["id"] + ".zip"

        def yield_file():
            for cur in kv.smembers(kv_batch_id_name):

                modified_at = datetime.now()
                mode = S_IFREG | 0o666
                file_name = os.path.basename(cur)
                if not os.path.exists(cur):
                    continue

                def reader(path=cur):
                    with open(path, "rb") as f:
                        while chunk := f.read(65536):
                            yield chunk

                yield (file_name, modified_at, mode, ZIP_32, reader())

        generator = stream_zip(yield_file())

        return BatchIdCardDownloadResult(
            "success", "Download Started", generator=generator, filename=file_name
        )
