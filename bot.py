import os, time, platform, subprocess
import telebot
from telebot import types

TOKEN = os.environ["BOT_TOKEN"]
bot = telebot.TeleBot(TOKEN)
START = time.time()

@bot.message_handler(commands=["start", "help"])
def start(m):
    bot.reply_to(m, "Тестовый бот на Redmi 9A (crDroid)\n"
        "/ping - задержка\n/info - инфо о сервере\n/buttons - inline-кнопки\n"
        "/keyboard - обычная клавиатура\n/poll - опрос\n/dice - кубик\n"
        "/photo - фото\n/doc - файл\n/typing - chat action\n/edit - редактирование сообщения\n"
        "Также: эхо текста, приём фото/файлов/геолокации/контактов, inline-режим (@бот текст)")

@bot.message_handler(commands=["ping"])
def ping(m):
    t = time.time()
    msg = bot.reply_to(m, "pong")
    bot.edit_message_text(f"pong {int((time.time()-t)*1000)} ms", m.chat.id, msg.message_id)

@bot.message_handler(commands=["info"])
def info(m):
    up = int(time.time() - START)
    try:
        bat = subprocess.run(["termux-battery-status"], capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        bat = "n/a (нужен termux-api)"
    bot.reply_to(m, f"Python {platform.python_version()}\n{platform.machine()}\nUptime бота: {up}s\nБатарея: {bat}")

@bot.message_handler(commands=["buttons"])
def buttons(m):
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("Нажми", callback_data="clicked"),
           types.InlineKeyboardButton("Ссылка", url="https://core.telegram.org/bots/api"))
    bot.send_message(m.chat.id, "Inline-кнопки:", reply_markup=kb)

@bot.callback_query_handler(func=lambda c: True)
def cb(c):
    bot.answer_callback_query(c.id, "Callback работает!")
    bot.edit_message_text("Кнопка нажата ✅", c.message.chat.id, c.message.message_id)

@bot.message_handler(commands=["keyboard"])
def keyboard(m):
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add(types.KeyboardButton("Контакт", request_contact=True),
           types.KeyboardButton("Геолокация", request_location=True))
    kb.add("Убрать клавиатуру")
    bot.send_message(m.chat.id, "Reply-клавиатура:", reply_markup=kb)

@bot.message_handler(commands=["poll"])
def poll(m):
    bot.send_poll(m.chat.id, "Бот работает?", ["Да", "Конечно"], is_anonymous=False)

@bot.message_handler(commands=["dice"])
def dice(m):
    bot.send_dice(m.chat.id)

@bot.message_handler(commands=["photo"])
def photo(m):
    bot.send_photo(m.chat.id, "https://picsum.photos/400/300", caption="Фото по URL")

@bot.message_handler(commands=["doc"])
def doc(m):
    bot.send_document(m.chat.id, ("hello.txt", b"Hello from Redmi 9A\n"))

@bot.message_handler(commands=["typing"])
def typing(m):
    bot.send_chat_action(m.chat.id, "typing"); time.sleep(2)
    bot.reply_to(m, "Печатал 2 секунды")

@bot.message_handler(commands=["edit"])
def edit(m):
    msg = bot.send_message(m.chat.id, "3")
    for i in (2, 1):
        time.sleep(1); bot.edit_message_text(str(i), m.chat.id, msg.message_id)
    time.sleep(1); bot.edit_message_text("Готово", m.chat.id, msg.message_id)

@bot.message_handler(content_types=["photo", "document", "location", "contact", "voice", "sticker", "video"])
def media(m):
    bot.reply_to(m, f"Получил: {m.content_type}")

@bot.inline_handler(lambda q: True)
def inline(q):
    r = types.InlineQueryResultArticle("1", "Эхо: " + (q.query or "..."),
        types.InputTextMessageContent(q.query or "пусто"))
    bot.answer_inline_query(q.id, [r], cache_time=1)

@bot.message_handler(func=lambda m: m.text == "Убрать клавиатуру")
def rm(m):
    bot.send_message(m.chat.id, "Убрана", reply_markup=types.ReplyKeyboardRemove())

@bot.message_handler(func=lambda m: True)
def echo(m):
    bot.reply_to(m, m.text)

if __name__ == "__main__":
    print("bot started", flush=True)
    bot.infinity_polling(skip_pending=True)
