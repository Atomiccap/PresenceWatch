# Identify which camera index is the monitor IR by sampling frames.
# Prints color-vs-grayscale stats and face counts. Does NOT save any image.
import cv2
import numpy as np

cascade_path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
face_cascade = cv2.CascadeClassifier(cascade_path)
print("cascade loaded:", not face_cascade.empty())

for idx in (0, 1):
    cap = cv2.VideoCapture(idx, cv2.CAP_DSHOW)
    if not cap.isOpened():
        print(f"index={idx} cannot open")
        continue
    print(f"\n=== index {idx} ===")
    for sample in range(3):
        ok, frame = cap.read()
        if not ok:
            print(f"  sample {sample}: read failed")
            continue
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        # Colorfulness: mean absolute diff between B and R channels. IR is near 0.
        ch = cv2.split(frame.astype(np.int16))
        colorfulness = float(np.mean(np.abs(ch[0] - ch[2])))
        mean_lum = float(np.mean(gray))
        faces = face_cascade.detectMultiScale(
            gray, scaleFactor=1.1, minNeighbors=5, minSize=(80, 80)
        )
        print(f"  sample {sample}: colorfulness={colorfulness:.1f} mean_lum={mean_lum:.1f} faces={len(faces)}")
    cap.release()
