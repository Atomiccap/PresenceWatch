# Probe cameras across backends and a wider index range.
import cv2

print("opencv version:", cv2.__version__)
backends = [
    ("MSMF", cv2.CAP_MSMF),
    ("DSHOW", cv2.CAP_DSHOW),
    ("ANY", cv2.CAP_ANY),
]

for bname, bval in backends:
    print(f"\n=== backend {bname} ===")
    opened_any = False
    for idx in range(12):
        cap = cv2.VideoCapture(idx, bval)
        if not cap.isOpened():
            cap.release()
            continue
        opened_any = True
        ok, frame = cap.read()
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        fps = cap.get(cv2.CAP_PROP_FPS)
        print(f"  index={idx} opened=True read={ok} size={w}x{h} fps={fps:.1f}")
        cap.release()
    if not opened_any:
        print("  (no camera opened on this backend)")
