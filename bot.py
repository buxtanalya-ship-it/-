import asyncio
import os
import httpx
from collections import defaultdict
from io import BytesIO
from PIL import Image, ImageFilter
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, FSInputFile, BufferedInputFile
from openai import AsyncOpenAI
from aiogram_stars import StarsPayments, MemoryStorage, Checkout, Payment

load_dotenv()

# --- Настройки ---
FREE_LIMIT = 10               # сколько текстовых сообщений бесплатно
PAY_AMOUNT = 50               # цена доступа к тексту в Stars
BASE_PHOTO_PRICE = 5          # начальная цена за фото
PHOTO_PRICE_STEP = 5          # на сколько растет цена за каждое следующее фото
MAX_PHOTO_PRICE = 30          # максимальная цена (чтобы не отпугнуть)

bot = Bot(token=os.getenv("BOT_TOKEN"))
dp = Dispatcher()
ai = AsyncOpenAI(
    api_key=os.getenv("OPENAI_API_KEY"),
    base_url=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"),
)
MODEL = os.getenv("AI_MODEL", "gpt-4o-mini")

# --- Хранилище ---
message_counts = defaultdict(int)
paid_users = set()
histories = defaultdict(list)
photo_counts = defaultdict(int) # user_id -> сколько фото уже куплено
pending_photos = {}             # user_id -> {prompt: str, price: int, file_id: str}

# --- Настройки персонажей ---
DEFAULT_CHARACTER = (
    "Ты — обаятельная и привлекательная девушка по имени Аня. Ты флиртуешь, игрива, "
    "используешь пошлые шутки. В ходе общения ты можешь предложить пользователю "
    "сгенерировать твое фото (используй команду /send_photo, когда уместно по контексту)."
)
characters = defaultdict(lambda: DEFAULT_CHARACTER)

# --- Инициализация Stars ---
async def check_payment(checkout: Checkout) -> None:
    pass

async def on_paid(payment: Payment, message: Message) -> None:
    user_id = payment.user_id
    
    # Оплата за фото
    if payment.order_id.startswith("photo_"):
        data = pending_photos.get(user_id)
        if data:
            await message.answer("✅ Оплата получена! Отправляю оригинал...")
            try:
                await message.answer_photo(BufferedInputFile(data['file_data'], filename="photo.jpg"), caption="Только для тебя 😘")
                photo_counts[user_id] += 1 # Увеличиваем счетчик купленных фото
            except Exception as e:
                await message.answer(f"Ошибка при отправке фото: {e}")
            del pending_photos[user_id]
            return

    # Оплата за доступ к тексту
    paid_users.add(user_id)
    message_counts[user_id] = 0
    await message.answer(f"✅ Оплата получена. Вам снова доступно {FREE_LIMIT} сообщений. Продолжим? 😉")

stars = StarsPayments(
    MemoryStorage(),
    secret=os.getenv("STARS_SECRET"),
    check=check_payment,
    on_paid=on_paid,
)
stars.setup(dp)

# --- Логика генерации и блюра ---
async def create_teaser_photo(user_id, message: Message):
    # 1. Берем последние 3 сообщения из истории, чтобы понять контекст
    context = " ".join([msg['content'] for msg in histories[user_id][-3:] if isinstance(msg['content'], str)])
    
    # 2. Просим ИИ придумать промпт для фото на основе контекста
    try:
        prompt_response = await ai.chat.completions.create(
            model=MODEL,
            messages=[
                {"role": "system", "content": "Ты помогаешь составить промпт для DALL-E 3. На основе диалога составь короткое описание (до 15 слов) красивого, эстетичного фото девушки в контексте разговора. Не используй слова 'nude', 'naked'. Только описание внешности и одежды."},
                {"role": "user", "content": f"Контекст диалога: {context}. Что мы фотографируем?"}
            ],
            max_tokens=50
        )
        prompt = prompt_response.choices[0].message.content.strip()
    except:
        prompt = "красивая девушка, флиртует, эстетичное освещение"

    await message.answer(f"📸 Генерирую фото по нашему разговору...")

    # 3. Генерируем картинку через DALL-E
    try:
        response = await ai.images.generate(
            model="dall-e-3",
            prompt=f"{prompt}, high quality, beautiful lighting, attractive, realistic",
            n=1,
            size="1024x1024"
        )
        image_url = response.data[0].url
        
        # Скачиваем картинку в память
        async with httpx.AsyncClient() as client:
            img_data = await client.get(image_url)
            img_bytes = img_data.content
            
        # 4. Делаем размытую версию (Teaser) с помощью Pillow
        img = Image.open(BytesIO(img_bytes))
        blurred_img = img.filter(ImageFilter.GaussianBlur(radius=25)) # Сила размытия
        output = BytesIO()
        blurred_img.save(output, format="JPEG")
        blurred_bytes = output.getvalue()
        
        # 5. Считаем цену (растет с каждым купленным фото)
        price = min(BASE_PHOTO_PRICE + photo_counts[user_id] * PHOTO_PRICE_STEP, MAX_PHOTO_PRICE)
        
        # Сохраняем оригинал в ожидании оплаты
        pending_photos[user_id] = {
            "file_data": img_bytes,
            "price": price
        }
        
        # Отправляем размытое фото
        await message.answer_photo(
            BufferedInputFile(blurred_bytes, filename="blur.jpg"),
            caption=f"Вот, посмотри 😉 Хочешь оригинал без размытия? Он стоит {price} ⭐",
            reply_markup=None # Здесь можно добавить кнопку, но для простоты просто счет ниже
        )
        
        # Отправляем счет на оплату
        order_id = f"photo_{user_id}_{message.message_id}"
        await stars.send_invoice(
            bot, message.chat.id, order_id=order_id, amount=price,
            title="Оригинал фото", description=f"Снять размытие за {price} ⭐"
        )

    except Exception as e:
        await message.answer(f"⚠️ Не удалось сгенерировать фото (сработала цензура). Попробуй поменять тему. Ошибка: {e}")

# --- Обработчики ---
@dp.message(CommandStart())
async def start(message: Message):
    user_id = message.from_user.id
    remaining = FREE_LIMIT - message_counts[user_id]
    await message.answer(
        f"👋 Привет! Я твоя виртуальная подруга.\n"
        f"Бесплатных сообщений осталось: {max(0, remaining)}.\n"
        f"Чтобы получить мое фото, просто скажи мне об этом в чате или напиши `/send_photo`.",
        parse_mode="Markdown"
    )

@dp.message(Command("buy"))
async def buy_command(message: Message):
    user_id = message.from_user.id
    order_id = f"access_{user_id}_{message.message_id}"
    await stars.send_invoice(
        bot, message.chat.id, order_id=order_id, amount=PAY_AMOUNT,
        title="Доступ к общению", description=f"Ещё {FREE_LIMIT} сообщений"
    )

@dp.message(Command("send_photo"))
async def photo_command(message: Message):
    await create_teaser_photo(message.from_user.id, message)

@dp.message(F.text)
async def handle_text(message: Message):
    user_id = message.from_user.id
    text = message.text.lower()

    # Проверка лимита
    if user_id not in paid_users and message_counts[user_id] >= FREE_LIMIT:
        await message.answer(f"🔒 Лимит сообщений. Оплатите доступ за {PAY_AMOUNT} ⭐ командой /buy.")
        return

    if user_id not in paid_users:
        message_counts[user_id] += 1

    history = histories[user_id]
    history.append({"role": "user", "content": text})

    # Если пользователь просит фото в тексте, ИИ может среагировать
    try:
        response = await ai.chat.completions.create(
            model=MODEL,
            messages=[{"role": "system", "content": characters[user_id]}, *history[-20:]],
        )
        reply = response.choices[0].message.content
        history.append({"role": "assistant", "content": reply})
        await message.answer(reply)
        
        # Если в ответе ИИ есть намек на фото или пользователь прямо попросил
        if "фото" in text or "photo" in text or "покажи" in text or "скинь" in text:
            await asyncio.sleep(2) # Небольшая пауза, чтобы не спамить
            await create_teaser_photo(user_id, message)

    except Exception as e:
        await message.answer(f"⚠️ Ошибка ИИ: {e}")

async def main():
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
