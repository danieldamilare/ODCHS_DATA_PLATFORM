import cv2
import os
import threading

_thread_local = threading.local()


YUNET_MODEL_PATH = os.path.join(
    os.path.dirname(__file__), "face_detection_yunet_2026may.onnx"
)

if not os.path.exists(YUNET_MODEL_PATH):
    raise FileNotFoundError(
        f"YuNet ONNX architecture file missing at expected location: {YUNET_MODEL_PATH}. "
        "Ensure the model file is committed to Git and pulled into this directory."
    )


def read_image(image_path_or_matrix):
    if isinstance(image_path_or_matrix, str):
        img = cv2.imread(image_path_or_matrix)
    else:
        img = image_path_or_matrix

    if img is None:
        raise ValueError("Image could not be loaded.")
    return img


def rotate_image(img_path, angle: int):
    img = read_image(img_path)
    if angle == 90:
        img = cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE)
    elif angle == 180:
        img = cv2.rotate(img, cv2.ROTATE_180)
    elif angle == 270:
        img = cv2.rotate(img, cv2.ROTATE_90_COUNTERCLOCKWISE)
    cv2.imwrite(img_path, img)


def downscale_image(img, target_width=1200):
    h_img, w_img = img.shape[:2]
    if w_img <= target_width:
        return img, 1.0
    scale_factor = target_width / w_img
    target_height = int(h_img * scale_factor)
    img_low_res = cv2.resize(
        img, (int(target_width), target_height), interpolation=cv2.INTER_AREA
    )
    return img_low_res, scale_factor


def is_image_too_blurry(image_path_or_matrix, threshold=100.0, logger=None):
    img = read_image(image_path_or_matrix)
    img, _ = downscale_image(img)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    laplacian_var = cv2.Laplacian(gray, cv2.CV_64F).var()
    if logger:
        logger.info(f"Image Sharpness Score (Laplacian Variance):  {laplacian_var:2f}")
    if laplacian_var < threshold:
        return True

    return False


def generate_crop_dimension_from_face(face_area, scale_factor, margin, h_img, w_img):
    x, y, w, h = (
        int(face_area[0] / scale_factor),
        int(face_area[1] / scale_factor),
        int(face_area[2] / scale_factor),
        int(face_area[3] / scale_factor),
    )
    pad_w = int(w * margin)
    pad_h = int(h * margin)

    x1 = max(0, x - pad_w)
    y1 = max(0, y - int(pad_h * 1.2))
    x2 = min(w_img, x + w + pad_w)
    y2 = min(h_img, y + h + int(pad_h * 1.2))
    return {"x1": x1, "x2": x2, "y1": y1, "y2": y2}


def _get_yunet_detector():
    detector = getattr(_thread_local, "detector", None)
    if detector is None:
        detector = cv2.FaceDetectorYN.create(
            model=YUNET_MODEL_PATH,
            config="",
            input_size=(0, 0),
            score_threshold=0.40,
            nms_threshold=0.20,
        )
        _thread_local.detector = detector
    return detector


def process_form_orientation_and_crop(img_path_or_matrix, margin=0.27, logger=None):
    print("About to start reading image")

    img = read_image(img_path_or_matrix)
    original_image = img
    h_img, w_img = img.shape[:2]

    wrong_dimension = w_img > h_img
    detector = _get_yunet_detector()

    img_low, scale_factor = downscale_image(img)
    print("downscaled image")

    img_approx = []  # guilty until proven innocent
    if wrong_dimension:
        img_approx.append(
            (cv2.ROTATE_90_CLOCKWISE, cv2.rotate(img_low, cv2.ROTATE_90_CLOCKWISE))
        )
        img_approx.append(
            (
                cv2.ROTATE_90_COUNTERCLOCKWISE,
                cv2.rotate(img_low, cv2.ROTATE_90_COUNTERCLOCKWISE),
            )
        )
    else:
        img_approx.append((None, img_low))
        img_approx.append((cv2.ROTATE_180, cv2.rotate(img_low, cv2.ROTATE_180)))

    for rot, img_low_res in img_approx:
        h_low, w_low = img_low_res.shape[:2]
        detector.setInputSize((w_low, h_low))
        h, w = (
            (w_img, h_img)
            if rot in (cv2.ROTATE_90_CLOCKWISE, cv2.ROTATE_90_COUNTERCLOCKWISE)
            else (h_img, w_img)
        )
        try:
            _, faces = detector.detect(img_low_res)

            if faces is None or len(faces) == 0:
                continue
            face_area = faces[0]
            result = generate_crop_dimension_from_face(
                face_area, scale_factor, margin, h, w
            )
            if (result["y2"] + result["y1"]) / 2 < h * 0.45:
                out_img = (
                    cv2.rotate(original_image, rot)
                    if rot is not None
                    else original_image
                )
                return out_img, result
        except Exception as e:
            if logger:
                logger.info(f"Encounter error on image: {e}")
            continue
    if logger:
        logger.info(
            "Error extracting passport: returning a negative coordinatine for error"
        )
    return original_image, {
        "x1": -1,
        "x2": -1,
        "y1": -1,
        "y2": -1,
    }  # Give up and return the first image (original if the image wasn't slanted in rotation)
