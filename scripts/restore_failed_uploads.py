"""Повторная загрузка фото, которые бэкенд отклонил, а бот ошибочно отметил как сохранённые.

Скрипт читает лог бота, находит загрузки, на которые бэкенд ответил
«Ошибка при создании поста», заново скачивает файлы из Telegram по file_id,
конвертирует DNG/HEIC в JPEG и создаёт посты через API.

Проверка «фото не старше 5 минут» не выполняется: фото были свежими в момент
исходной загрузки. Пост получит текущую дату создания, а не дату исходной загрузки.

Запуск внутри контейнера бота (там есть SECRET_KEY и WEB_SERVICE_URL):

    docker cp ~/orimi-bot-before-dng-fix.log orimi-bot:/app/old.log
    docker exec orimi-bot python -m scripts.restore_failed_uploads /app/old.log --shop-id 1570
    docker exec orimi-bot python -m scripts.restore_failed_uploads /app/old.log --shop-id 1570 --apply

Без --apply скрипт только показывает, что будет загружено.
"""

import argparse
import ast
import asyncio
import os
import re
import uuid

import aiohttp

from handlers.utils import convert_dng_to_jpeg, convert_heic_to_jpeg, save_file_to_post

RE_DOWNLOAD = re.compile(
    r"^(?P<ts>\S+ \S+) .*handle_file - Загрузка файла от (?P<tg>\d+): "
    r"file_id=(?P<file_id>[^,]+), path=(?P<path>[^,]+), name=(?P<name>.+)$"
)
RE_DATA = re.compile(r"save_file_to_post - Данные: (?P<data>\{.*\})$")
RE_FAILED = re.compile(r"save_file_to_post - Ошибка при создании поста\. Статус: (?P<status>\d+)")
RE_SUCCESS = re.compile(r"save_file_to_post - Файл успешно загружен")


def parse_failed_uploads(log_path: str) -> list[dict]:
    failed = []
    current = None
    with open(log_path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.rstrip("\n")
            if m := RE_DOWNLOAD.search(line):
                current = m.groupdict()
            elif current and (m := RE_DATA.search(line)):
                current["data"] = ast.literal_eval(m.group("data"))
            elif current and (m := RE_FAILED.search(line)):
                if "data" in current:
                    failed.append({**current, "status": m.group("status")})
                current = None
            elif RE_SUCCESS.search(line):
                current = None
    return failed


async def download_from_telegram(session: aiohttp.ClientSession, token: str, file_id: str, name: str) -> str:
    async with session.get(f"https://api.telegram.org/bot{token}/getFile", params={"file_id": file_id}) as r:
        body = await r.json()
    if not body.get("ok"):
        raise Exception(f"getFile: {body.get('description')}")
    tg_path = body["result"]["file_path"]

    os.makedirs("media/shelf", exist_ok=True)
    ext = os.path.splitext(name)[1] or os.path.splitext(tg_path)[1]
    save_path = f"media/shelf/{uuid.uuid4()}{ext}"
    async with session.get(f"https://api.telegram.org/file/bot{token}/{tg_path}") as r:
        if r.status != 200:
            raise Exception(f"скачивание файла: статус {r.status}")
        with open(save_path, "wb") as f:
            f.write(await r.read())

    ext = ext.lower()
    if ext == ".dng":
        save_path = await convert_dng_to_jpeg(save_path)
    elif ext in (".heic", ".heif"):
        save_path = await convert_heic_to_jpeg(save_path)
    return save_path


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("log", help="файл с логом бота")
    parser.add_argument("--shop-id", type=int, help="только этот магазин")
    parser.add_argument("--apply", action="store_true", help="действительно загрузить (иначе только список)")
    args = parser.parse_args()

    uploads = parse_failed_uploads(args.log)
    if args.shop_id is not None:
        uploads = [u for u in uploads if u["data"].get("shop_id") == args.shop_id]

    print(f"Найдено неудачных загрузок: {len(uploads)}")
    for u in uploads:
        d = u["data"]
        print(f"  {u['ts']}  shop_id={d.get('shop_id')}  {u['name']}  тип={d.get('post_type')}  статус={u['status']}")

    if not args.apply:
        print("\nЭто пробный запуск. Для загрузки добавьте --apply")
        return

    token = os.getenv("SECRET_KEY")
    ok = 0
    async with aiohttp.ClientSession() as session:
        for u in uploads:
            d = u["data"]
            label = f"{u['ts']} {u['name']} (shop_id={d.get('shop_id')})"
            try:
                path = await download_from_telegram(session, token, u["file_id"], u["name"])
                result = await save_file_to_post(
                    d["shop_id"],
                    os.path.relpath(path, "media"),
                    latitude=d.get("latitude"),
                    longitude=d.get("longitude"),
                    type_photo=d.get("post_type"),
                )
                if not result.get("success"):
                    raise Exception(f"бэкенд: статус={result.get('status')}, {result.get('error')}")
                ok += 1
                print(f"OK    {label}")
            except Exception as e:
                print(f"FAIL  {label}: {e}")

    print(f"\nВосстановлено {ok} из {len(uploads)}")


if __name__ == "__main__":
    asyncio.run(main())
