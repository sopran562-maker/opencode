import cv2
import numpy as np

# 1. إعدادات أبعاد الفيديو ومعدل الإطارات (720p HD @ 30fps)
width, height = 1280, 720
fps = 30
fourcc = cv2.VideoWriter_fourcc(*'mp4v')
video = cv2.VideoWriter('test_quiz.mp4', fourcc, fps, (width, height))

# الألوان المستخدمة (BGR وليس RGB)
bg_color = (40, 30, 30)      # خلفية داكنة مريحة للعين
text_color = (255, 255, 255) # لون أبيض
accent_color = (0, 215, 255) # لون ذهبي للنصوص المهمة
bar_color = (0, 255, 0)      # لون أخضر للعداد التنازلي

# --- الجزء الأول: شاشة السؤال (10 ثوانٍ = 300 إطار) ---
total_question_frames = 10 * fps

for frame_num in range(total_question_frames):
    frame = np.zeros((height, width, 3), dtype=np.uint8)
    frame[:] = bg_color
    
    # كتابة النصوص على الشاشة
    cv2.putText(frame, "GUESS THE ANIMAL!", (380, 180), cv2.FONT_HERSHEY_SIMPLEX, 1.5, text_color, 4)
    cv2.putText(frame, "Clue: The King of the Jungle", (320, 320), cv2.FONT_HERSHEY_SIMPLEX, 1.2, accent_color, 2)
    
    # حساب حركة العداد التنازلي (ينكمش من اليمين إلى اليسار)
    progress = (total_question_frames - frame_num) / total_question_frames
    bar_width = int(800 * progress)
    
    # رسم شريط الوقت في الأسفل
    cv2.rectangle(frame, (240, 550), (240 + bar_width, 575), bar_color, -1)
    
    video.write(frame)

# --- الجزء الثاني: شاشة الإجابة الصحيحة (3 ثوانٍ = 90 إطار) ---
total_answer_frames = 3 * fps

for frame_num in range(total_answer_frames):
    frame = np.zeros((height, width, 3), dtype=np.uint8)
    frame[:] = bg_color
    
    cv2.putText(frame, "TIME'S UP!", (500, 220), cv2.FONT_HERSHEY_SIMPLEX, 1.6, (0, 0, 255), 4) # أحمر
    cv2.putText(frame, "ANSWER: LION!", (450, 420), cv2.FONT_HERSHEY_SIMPLEX, 1.8, (0, 255, 0), 5) # أخضر
    
    video.write(frame)

video.release()
print("🎉 Done! 'test_quiz.mp4' has been created successfully!")
