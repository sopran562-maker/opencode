import cv2
import numpy as np

width, height = 1280, 720
fps = 30
duration = 5  # 5 ثوانٍ
fourcc = cv2.VideoWriter_fourcc(*'mp4v')
video = cv2.VideoWriter('/root/background.mp4', fourcc, fps, (width, height))

for frame_num in range(fps * duration):
    # خلفية داكنة جداً بنمط السايبربانك
    frame = np.zeros((height, width, 3), dtype=np.uint8)
    frame[:] = (25, 15, 20) # BGR
    
    cx, cy = width // 2, 320
    
    # 1. رسم شمس ريترو مضيئة في المنتصف
    cv2.circle(frame, (cx, cy), 90, (0, 100, 255), -1) # لون برتقالي نيون
    
    # 2. رسم خطوط الشبكة الأفقية المتحركة (تتحرك لأسفل)
    offset = (frame_num * 3) % 40
    for y in range(350, height, 35):
        current_y = y + offset
        if current_y < height:
            # جعل الخطوط تضيء أكثر كلما اقتربت من أسفل الشاشة
            alpha = (current_y - 350) / (height - 350)
            color = (int(255 * alpha), 0, int(150 * alpha)) # فوشي مضيء
            cv2.line(frame, (0, current_y), (width, current_y), color, 2)
            
    # 3. رسم خطوط المنظور الطولية (تخرج من الأفق)
    for x in range(-400, width + 400, 60):
        cv2.line(frame, (cx + (x - cx) // 8, cy + 30), (x, height), (255, 150, 0), 2) # أزرق نيوني
        
    video.write(frame)

video.release()
print("🎉 Done! Beautiful 'background.mp4' generated locally!")
