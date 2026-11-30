import os
import zipfile
import tempfile
import uuid as uuid_tools
import sqlalchemy as sa
from werkzeug.utils import secure_filename
from typing import Optional
import json
from app.enrollment.utils import generate_id_card_path
from app.enrollment.keys import EnrollmentKeys, EnrollmentIdCardKeys
from app import celery_app, kv, db
from app.enrollment.image_processing import (
    is_image_too_blurry,
    read_image,
    process_form_orientation_and_crop,
    downscale_image,
)
from app.enrollment.utils import is_image_extension
from app.enrollment.models import Form, FormStatus, BatchStatus, Batch
from app.enrollment.normalization import normalize_form_object
from app.enrollment.his_client import HISClient
from app.enrollment.idcard.generator import IdCardGenerator, ProgressEvent
from app.enrollment.extractors import UnsupportedFormatError, extractors

from flask import current_app
from app.enrollment.llm.clients import (
    RateLimitExceeded,
    gemini_client,
    ServerConnectionError,
)
from celery import group, chord
from time import perf_counter
import cv2
import traceback
from datetime import datetime
from dataclasses import asdict


def mark_batch_failed(batch_id: str, msg: str):
    kv_batch_name = EnrollmentKeys.get_job_key(batch_id)
    channel = EnrollmentKeys.get_job_channel(batch_id)

    db.session.rollback()
    kv.hset(kv_batch_name, mapping={"status": "FAILED", "msg": msg})
    db.session.execute(
        sa.update(Batch).where(Batch.uuid == batch_id).values(status=BatchStatus.FAILED)
    )
    db.session.commit()
    kv.publish(channel, json.dumps({"type": "status", "status": "FAILED", "msg": msg}))


@celery_app.task(ignore_result=True)
def extract_for_processing(path: str, batch_id: str):
    kv_batch_name = EnrollmentKeys.get_job_key(batch_id)
    channel = EnrollmentKeys.get_job_channel(batch_id)

    batch = db.session.scalar(sa.select(Batch).where(Batch.uuid == batch_id))
    print("Got batch", batch)
    if not batch:
        kv.hset(kv_batch_name, mapping={"status": "FAILED", "msg": "Batch not found"})
        return

    try:
        folder = os.path.join(current_app.config["BASE_DIR"], "forms", str(batch_id))
        os.makedirs(folder, exist_ok=True)

        res = extractors.extract(path, folder)
        batch_total = len(res)
        form_uuids = []

        for idx, form_path in enumerate(res, start=1):
            new_form = Form(
                uuid=str(uuid_tools.uuid4()),
                img_path=form_path,
                batch_id=batch.id,
                sequence=idx,
                status=FormStatus.PENDING,
            )
            db.session.add(new_form)
            form_uuids.append(str(new_form.uuid))

        db.session.commit()
        kv.hset(kv_batch_name, mapping={"status": "PROCESSING"})

        kv.hset(
            EnrollmentKeys.get_job_key(batch.uuid),
            mapping={
                "status": "PROCESSING",
                "total": len(res),
                "done": 0,
                "remaining": len(res),
            },
        )
        status = kv.hgetall(kv_batch_name)
        kv.publish(channel, json.dumps({"type": "status", **status}))

        job_group = group(process_image_pipeline.s(uuid) for uuid in form_uuids)
        job_group.apply_async()

    except UnsupportedFormatError as e:
        mark_batch_failed(batch_id, str(e))

    except (FileNotFoundError, NotADirectoryError) as e:
        mark_batch_failed(batch_id, "Internal storage error")
        raise

    except Exception as e:
        db.session.rollback()
        kv.hset(
            kv_batch_name,
            mapping={"status": "FAILED", "msg": f"Unknown internal error occurred"},
        )
        try:
            db.session.execute(
                sa.update(Batch)
                .where(Batch.uuid == batch_id)
                .values(status=BatchStatus.FAILED)
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
        raise
    finally:
        if os.path.exists(path):
            os.remove(path)


def _finalize_image_processing(batch_name: str, batch_id: str, form: Form):
    kv.hincrby(batch_name, "done", 1)
    ret = kv.hincrby(batch_name, "remaining", -1)
    status = kv.hgetall(batch_name)

    payload = {
        "type": "form_ready",
        "id": form.uuid,
        "status": form.status.value,
        "surname": form.surname or "",
        "firstname": form.firstname or "",
    }
    if ret == 0:
        db.session.execute(
            sa.update(Batch)
            .where(Batch.uuid == batch_id)
            .values(status=BatchStatus.DONE)
        )
        db.session.commit()
        status["status"] = "done"
        kv.delete(batch_name)
    channel = EnrollmentKeys.get_job_channel(batch_id)
    kv.publish(channel, json.dumps(payload))

    status_payload = {"type": "status", **status}
    kv.publish(channel, json.dumps(status_payload))


def llm_extract(img_path):
    return gemini_client(img_path)


def _process_image_pipeline(form: Form, batch: Batch):
    t0 = perf_counter()
    image_matrix = read_image(form.img_path)
    print(f"read_image: {perf_counter() - t0:.3f}s")

    t0 = perf_counter()
    if is_image_too_blurry(image_matrix):
        form.status = FormStatus.NEED_RESCAN
        form.reason = "Image is too blurry. Please rescan"
        db.session.commit()
        return
    print(f"blur: {perf_counter() - t0:.3f}s")

    t0 = perf_counter()
    correct_form, coords = process_form_orientation_and_crop(image_matrix)
    correct_form, scale = downscale_image(correct_form, target_width=1700)
    if scale != 1.0 and coords["x1"] != -1:
        coords = {k: int(v * scale) for k, v in coords.items()}

    print(f"yunet crop and orientation correction: {perf_counter() - t0:.3f}s")

    desc, path = tempfile.mkstemp(suffix=".webp")
    os.close(desc)
    cv2.imwrite(path, correct_form, [cv2.IMWRITE_WEBP_QUALITY, 90])

    base, _ = os.path.splitext(form.img_path)
    new_img_path = base + ".webp"

    os.replace(path, new_img_path)
    old_path = form.img_path
    form.img_path = new_img_path
    form_uuid = form.uuid

    batch_info = {
        "lga_no": batch.lga_no,
        "ward_no": batch.ward_no,
        "facility_no": batch.facility_no,
    }

    db.session.add(form)
    db.session.commit()

    if old_path != new_img_path and os.path.exists(old_path):
        os.remove(old_path)

    db.session.remove()

    t0 = perf_counter()
    res = llm_extract(new_img_path)
    print(f"gemini: {perf_counter() - t0:.3f}s")

    form = db.session.scalar(sa.select(Form).where(Form.uuid == form_uuid))

    form = normalize_form_object(form, batch_info, res, coords)
    form.status = FormStatus.READY

    db.session.add(form)
    db.session.commit()
    return form


@celery_app.task(bind=True, max_retries=None, ignore_result=True)
def process_image_pipeline(self, form_id: str, is_batch=True):
    form: Optional[Form] = db.session.scalar(
        sa.select(Form).where(Form.uuid == form_id)
    )
    if not form or form.status != FormStatus.PENDING:
        return

    batch = form.batch
    batch_id = batch.uuid
    batch_name = EnrollmentKeys.get_job_key(batch_id)

    try:
        processed_form = _process_image_pipeline(form, batch)
        if is_batch:
            _finalize_image_processing(batch_name, batch_id, processed_form)

    except RateLimitExceeded:
        traceback.print_exc()
        countdown = min(45 * (self.request.retries + 1), 5 * 60)
        raise self.retry(countdown=countdown)
    except ServerConnectionError:
        countdown = min(60 * 3 * (self.request.retries + 1), 15 * 60)
        raise self.retry(countdown=countdown)

    except Exception as e:
        traceback.print_exc()
        db.session.rollback()
        active_form = db.session.scalar(sa.select(Form).where(Form.uuid == form_id))
        try:
            if active_form:
                active_form.status = FormStatus.ERROR
                active_form.error_message = str(e)
                db.session.commit()
        except Exception:
            traceback.print_exc()
            db.session.rollback()
        if is_batch and active_form:
            _finalize_image_processing(batch_name, batch_id, active_form)


@celery_app.task
def get_his_id_card_payload(path: str, enroll_no: str, batch_id: str):
    kv_status_key = EnrollmentIdCardKeys.get_job_key(batch_id)
    channel = EnrollmentIdCardKeys.get_job_channel(batch_id)
    try:
        client = HISClient()
        result = client.fetch_id_details_from_his(enroll_no)
        outcome = result.success
    except Exception:
        result = None
        outcome = False

    fetched = int(kv.hincrby(kv_status_key, "fetched", 1))
    total = int(kv.hget(kv_status_key, "total") or 0)
    kv.publish(
        channel,
        json.dumps(
            {
                "type": "fetch_progress",
                "fetched": fetched,
                "total": total,
                "enrollee_no": enroll_no,
                "success": outcome,
            }
        ),
    )
    return (path, asdict(result)) if result and result.success else None


@celery_app.task(ignore_result=True)
def generate_id_card(result, batch_id):
    kv_batch_id_name = EnrollmentIdCardKeys.get_download_paths(batch_id)
    kv_batch_id_status = EnrollmentIdCardKeys.get_job_key(batch_id)

    kv.hset(kv_batch_id_status, "status", "generating")
    to_generate = []
    for res in result:
        if res is None:
            kv.hincrby(kv_batch_id_status, "failed", 1)
            continue
        path, cur = res

        if not cur["success"]:
            kv.hincrby(kv_batch_id_status, "failed", 1)
            continue
        to_generate.append((path, cur["payload"]))

    channel = EnrollmentIdCardKeys.get_job_channel(batch_id)

    def publish_update_idcard_status(event: ProgressEvent):
        completed = int(kv.hincrby(kv_batch_id_status, "completed", 1))
        all_data = kv.hgetall(kv_batch_id_status)
        success = int(all_data.get("success", 0))
        failed = int(all_data.get("failed", 0))
        total = int(all_data.get("total", 0))
        if event.success:
            success = int(kv.hincrby(kv_batch_id_status, "success", 1))
            kv.sadd(kv_batch_id_name, event.path)
        else:
            failed = int(kv.hincrby(kv_batch_id_status, "failed", 1))

        payload = {
            "type": "generate_progress",
            "completed": completed,
            "total": total,
            "status": all_data.get("status", ""),
            "failed": failed,
            "success": success,
        }
        kv.publish(channel, json.dumps(payload))

    generator = IdCardGenerator()
    generator.create_id_card_sync(to_generate, publish_update_idcard_status)
    kv.hset(kv_batch_id_status, "status", "done")
    payload = {"type": "done"}
    kv.publish(channel, json.dumps(payload))
    kv.expire(kv_batch_id_name, 86400)
    kv.expire(kv_batch_id_status, 86400)


@celery_app.task(ignore_result=True)
def start_id_card_generate_job(batch_id: str):
    batch = db.session.scalar(sa.select(Batch).where(Batch.uuid == batch_id))
    if not batch:
        return
    forms = db.session.scalars(
        sa.select(Form).where(
            Form.batch_id == batch.id,
            Form.status == FormStatus.ENROLLED,
            Form.enrollee_number.isnot(None),
        )
    ).all()
    kv_batch_id_name = EnrollmentIdCardKeys.get_download_paths(batch_id)
    kv_batch_id_status = EnrollmentIdCardKeys.get_job_key(batch_id)

    if not forms:
        return

    already_succeed = 0
    task_headers = []
    for form in forms:
        id_path = generate_id_card_path(
            form.uuid, form.firstname, form.othername, form.surname
        )

        if os.path.exists(id_path):
            kv.sadd(kv_batch_id_name, id_path)
            already_succeed += 1
            continue

        enrollee_number = form.enrollee_number
        payload = {"path": id_path, "enroll_no": enrollee_number, "batch_id": batch_id}
        task_headers.append(get_his_id_card_payload.s(**payload))

    kv.hset(
        kv_batch_id_status,
        mapping={
            "total": len(forms),
            "status": "fetching" if task_headers else "done",
            "success": already_succeed,
            "completed": already_succeed,
            "failed": 0,
            "fetched": 0,
            "time_started": datetime.timestamp(datetime.now()),
        },
    )

    if task_headers:
        callback = generate_id_card.s(batch_id)
        chord(task_headers)(callback)
    else:
        payload = {"type": "done"}
        kv.publish(EnrollmentIdCardKeys.get_job_channel(batch_id), json.dumps(payload))
