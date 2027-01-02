"""Keep the FlashHead Lite MPS pipeline resident."""

import gc
import math
import os
from pathlib import Path
import subprocess
import sys

from protocol import Failure, emit, output_channel, serve, where

FACE_RATIO = 2.5  # the crop's width over the face's: 2 is a tight headshot, 3 takes in the shoulders
WINDOW_SAMPLES = 3  # frames of the first window looked at for a face, to give up on a bad clip early
CLIP_SAMPLES = 5  # and of the whole clip


def main():
    output = output_channel()
    source, model, audio_model, ffmpeg = sys.argv[1:]
    try:
        import face
        face.self_check()
    except Exception as error:  # without a working detector every note is a gamble: don't start
        emit(output, "error", code="face-check-failed", where=where(error))
        raise SystemExit(1) from None
    sys.path.insert(0, source)
    os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
    import librosa
    import mps_adapter  # noqa: F401  (installs the pinned port's MPS shims)
    import numpy as np
    import soundfile as sf
    import torch
    from flash_head.inference import (
        get_pipeline, get_base_data, get_infer_params, get_audio_embedding, run_pipeline,
    )
    from flash_head.utils.facecrop import get_scaled_bbox
    from PIL import Image, ImageOps

    if not torch.backends.mps.is_available():
        raise RuntimeError("FlashHead requires MPS")
    pipeline = get_pipeline(world_size=1, ckpt_dir=model, model_type="lite", wav2vec_dir=audio_model)
    params = get_infer_params()
    size = (params["width"], params["height"])

    def prepare(request):
        """The picture to animate. A round video note is a talking head, so a picture with one face is cropped to it,
        head and shoulders, and the mouth and eyes fill enough of the frame to move. A still with no face gives way to
        the outfit's portrait. Several faces (the crop could land on someone else), or none anywhere: the whole picture.
        """
        for path in filter(None, (request["portrait"], request.get("fallback"))):
            image = Image.open(path).convert("RGB")
            boxes = face.main_faces(face.faces(np.array(image)))
            if boxes:
                break
        if len(boxes) == 1:
            image = get_scaled_bbox(boxes[0], *image.size, FACE_RATIO, image).resize(size)
        return image

    torch.mps.synchronize()
    torch.mps.empty_cache()

    @torch.inference_mode()
    def render(request):
        picture = prepare(request)
        # Judged as the animator will see it, cut to the clip's shape: a clip can only lose a face it was given.
        had_face = bool(face.faces(np.array(ImageOps.fit(picture, size))))
        # Cropped here, not by the port: it swallows anything its own crop raises and animates the whole picture.
        condition_path = os.path.join(os.path.dirname(request["output"]), "condition.png")
        picture.save(condition_path)
        get_base_data(pipeline, cond_image_path_or_dir=condition_path, base_seed=request["seed"], use_face_crop=False)
        sample_rate = params["sample_rate"]
        fps = params["tgt_fps"]
        frame_num = params["frame_num"]
        motion_frames = params["motion_frames_num"]
        stride = frame_num - motion_frames
        signal, source_rate = sf.read(request["audio"], dtype="float32")
        if signal.ndim == 2:
            signal = signal.mean(axis=1)
        duration = len(signal) / source_rate
        signal = librosa.resample(signal, orig_sr=source_rate, target_sr=sample_rate)
        # Include the final window even when it is only partially filled.
        needed_frames = math.ceil(duration * fps)
        chunks = 1 + max(0, math.ceil((needed_frames - frame_num) / stride))
        padded_samples = (frame_num + (chunks - 1) * stride) * sample_rate // fps
        signal = np.pad(signal[:padded_samples], (0, max(0, padded_samples - len(signal))))
        embedding = get_audio_embedding(pipeline, signal)
        if embedding.shape[1] < frame_num + (chunks - 1) * stride:
            raise RuntimeError(f"short embedding {embedding.shape} for {chunks} windows")

        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-n",
               "-f", "rawvideo", "-pix_fmt", "rgb24",
               "-s", f"{params['width']}x{params['height']}", "-r", str(fps), "-i", "-",
               "-i", request["audio"], "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264",
               "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p", "-c:a", "aac",
               "-ac", "1", "-movflags", "+faststart", "-shortest", request["output"]]
        frames_written = 0
        samples = face.spread(needed_frames, CLIP_SAMPLES)
        sampled = []
        encoder = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        try:
            try:
                for index in range(chunks):
                    start_frame = index * stride
                    condition = embedding[:, start_frame:start_frame + frame_num].contiguous()
                    frames = run_pipeline(pipeline, condition)
                    if index:
                        frames = frames[motion_frames:]
                    frames = frames[:needed_frames - frames_written]
                    pixels = frames.to(torch.uint8).cpu().numpy()
                    if had_face:
                        # A garbled clip is garbled from the start: giving up now saves the rest of the render.
                        if not index and face.mostly_faceless(
                                [pixels[i] for i in face.spread(len(pixels), WINDOW_SAMPLES)]):
                            raise Failure("no-face-in-clip")
                        sampled += [pixels[i - frames_written].copy() for i in samples
                                    if 0 <= i - frames_written < len(pixels)]
                    encoder.stdin.write(pixels.tobytes())
                    frames_written += len(pixels)
                    del pixels, frames, condition
            finally:
                encoder.stdin.close()
                code = encoder.wait()
            if code or frames_written != needed_frames:
                raise RuntimeError(f"encode status {code}, frames {frames_written}/{needed_frames}")
            if had_face and face.mostly_faceless(sampled):
                raise Failure("no-face-in-clip")
        except Exception:
            Path(request["output"]).unlink(missing_ok=True)  # never leave a half or garbled clip behind
            raise
        del embedding
        gc.collect()
        torch.mps.synchronize()
        torch.mps.empty_cache()

    serve(output, render)


if __name__ == "__main__":
    main()
