import sys
import random
import os
from PIL import Image, ImageDraw, ImageFont
import arabic_reshaper
from bidi.algorithm import get_display

width, height = 1280, 720
fps = 30

# المسار الثابت والمضمون الآن بعد النقل
font_path = "/root/live_font.ttf"

if os.path.exists(font_path):
    font_en = ImageFont.truetype(font_path, 38)
    font_ar = ImageFont.truetype(font_path, 42)
    font_clue = ImageFont.truetype(font_path, 32)
    font_answer = ImageFont.truetype(font_path, 50)
else:
    font_en = font_ar = font_clue = font_answer = ImageFont.load_default()

quizzes = [
    {
        "q_en": "GUESS THE ANIMAL", 
        "q_ar": "خَمِّن اسم الحَيَوَان", 
        "clue": "مَلِك الغَابَة ويَتَمَيَّز بقُوَّتِه وهَيْبَتِه العَالِيَة", 
        "a_en": "ANSWER: LION",
        "a_ar": "الإِجَابَة: الأَسَد"
    },
    {
        "q_en": "GUESS THE PLANET", 
        "q_ar": "خَمِّن اسم الكَوْكَب", 
        "clue": "Kَوْكَب الأَحْمَر وهو رَابِع كَوَاكِب المَجْمُوعَة الشَّمْسِيَّة", 
        "a_en": "ANSWER: MARS",
        "a_ar": "الإِجَابَة: المِرِّيخ"
    },
    {
        "q_en": "GUESS THE COUNTRY", 
        "q_ar": "خَمِّن اسم الدَّوْلَة", 
        "clue": "أَرْض الكِنَانَة وتَحْتَوِي على الأَهْرَامَات العَظِيمَة", 
        "a_en": "ANSWER: EGYPT",
        "a_ar": "الإِجَابَة: مِصْر"
    },
    {
        "q_en": "GUESS THE FRUIT", 
        "q_ar": "خَمِّن اسم الفَاكِهَة", 
        "clue": "تُفَّاحَة وَاحِدَة مِنهَا يَوْمِيّاً تَغْنِيكَ عَن الطَّبِيب", 
        "a_en": "ANSWER: APPLE",
        "a_ar": "الإِجَابَة: التُّفَّاح"
    },
    {
        "q_en": "GUESS THE GAME", 
        "q_ar": "خَمِّن اسم اللُّعْبَة", 
        "clue": "عَالَم مِن الكُتَل والمُكَعَّبَات اللانِهَائِيَّة لِلبِنَاء والتَّعْدِين", 
        "a_en": "ANSWER: MINECRAFT",
        "a_ar": "الإِجَابَة: مَايْن كْرَافت"
    }
]

total_question_frames = 10 * fps
total_answer_frames = 3 * fps

def process_text(text):
    reshaped = arabic_reshaper.reshape(text)
    return get_display(reshaped)

def create_gradient_background(w, h):
    base = Image.new("RGB", (w, h))
    top_color = (22, 16, 42)
    bottom_color = (12, 22, 48)
    for y in range(h):
        r = int(top_color[0] + (bottom_color[0] - top_color[0]) * (y / h))
        g = int(top_color[1] + (bottom_color[1] - top_color[1]) * (y / h))
        b = int(top_color[2] + (bottom_color[2] - top_color[2]) * (y / h))
        for x in range(w):
            base.putpixel((x, y), (r, g, b))
    return base

bg_template = create_gradient_background(width, height)

while True:
    quiz = random.choice(quizzes)
    
    q_ar_proc = process_text(quiz["q_ar"])
    clue_proc = process_text(quiz["clue"])
    a_ar_proc = process_text(quiz["a_ar"])
    time_up_ar = process_text("انْتَهَى الوَقْت")
    time_up_en = "TIME'S UP"

    for frame_num in range(total_question_frames):
        img = bg_template.copy()
        draw = ImageDraw.Draw(img)
        
        draw.rounded_rectangle([120, 60, 1160, 500], radius=25, fill=(32, 32, 64, 130), outline=(0, 215, 255), width=4)
        
        draw.text((width/2, 140), quiz["q_en"], fill=(200, 220, 255), font=font_en, anchor="mm")
        draw.text((width/2, 230), q_ar_proc, fill=(255, 255, 255), font=font_ar, anchor="mm")
        
        draw.line([250, 300, 1030, 300], fill=(50, 60, 100), width=2)
        draw.text((width/2, 380), clue_proc, fill=(0, 215, 255), font=font_clue, anchor="mm")
        
        progress = (total_question_frames - frame_num) / total_question_frames
        bar_width = int(920 * progress)
        
        draw.rounded_rectangle([180, 570, 1100, 590], radius=10, fill=(25, 25, 45))
        if bar_width > 0:
            draw.rounded_rectangle([180, 570, 180 + bar_width, 590], radius=10, fill=(255, 0, 128))
            
        sys.stdout.buffer.write(img.tobytes())
        
    for frame_num in range(total_answer_frames):
        img = bg_template.copy()
        draw = ImageDraw.Draw(img)
        
        draw.rounded_rectangle([120, 60, 1160, 520], radius=25, fill=(15, 45, 32, 140), outline=(0, 255, 128), width=4)
        
        draw.text((width/2, 130), time_up_en, fill=(255, 80, 80), font=font_en, anchor="mm")
        draw.text((width/2, 210), time_up_ar, fill=(255, 80, 80), font=font_ar, anchor="mm")
        
        draw.line([250, 280, 1030, 280], fill=(40, 80, 60), width=2)
        
        draw.text((width/2, 350), quiz["a_en"], fill=(0, 255, 128), font=font_answer, anchor="mm")
        draw.text((width/2, 440), a_ar_proc, fill=(255, 255, 255), font=font_answer, anchor="mm")
        
        sys.stdout.buffer.write(img.tobytes())
