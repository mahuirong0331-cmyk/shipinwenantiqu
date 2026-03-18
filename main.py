import os
import re
import uuid
import json
import httpx
import asyncio
from fastapi import FastAPI, BackgroundTasks, Request
from moviepy import VideoFileClip
from faster_whisper import WhisperModel

# =================================================================
APP_ID = "cli_a933d7d807389cc2"
APP_SECRET = "HQgtMVPqIRPch0QsOF5kDSYQRDxrdUbV"
VERIFICATION_TOKEN = "qI1VeEdldFjyv4drPBK2DdwR5EjcuLaN"
APP_TOKEN = "SBfCbiiuKaFWQtssA34c9yWDn9c"
TABLE_ID = "tblguR04kELJDduV"
ALAPI_TOKEN = "6wbmswwoeabdyyf5wx9jfan5vsi2qi"
RESULT_COLUMN_NAME = "提取文案"
LINK_COLUMN_NAME = "链接"
# =================================================================

app = FastAPI()

print("正在加载 Whisper AI 模型...")
model = WhisperModel("base", device="cpu", compute_type="int8")


async def get_tenant_access_token():
    url = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
    async with httpx.AsyncClient() as client:
        resp = await client.post(url, json={"app_id": APP_ID, "app_secret": APP_SECRET})
        return resp.json().get("tenant_access_token")


async def add_feishu_record(video_url: str):
    token = await get_tenant_access_token()
    if not token:
        print("[错误] 无法获取飞书 Access Token")
        return None
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{APP_TOKEN}/tables/{TABLE_ID}/records"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    data = {"fields": {LINK_COLUMN_NAME: video_url}}
    async with httpx.AsyncClient() as client:
        resp = await client.post(url, headers=headers, json=data)
        result = resp.json()
        if result.get("code") == 0:
            record_id = result["data"]["record"]["record_id"]
            print(f"[成功] 已新增记录到多维表格，record_id: {record_id}")
            return record_id
        else:
            print(f"[失败] 新增记录失败: {result}")
            return None


async def update_feishu_record(record_id, text):
    token = await get_tenant_access_token()
    if not token:
        print("[错误] 无法获取飞书 Access Token")
        return
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{APP_TOKEN}/tables/{TABLE_ID}/records/{record_id}"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    data = {"fields": {RESULT_COLUMN_NAME: text}}
    async with httpx.AsyncClient() as client:
        resp = await client.put(url, headers=headers, json=data)
        if resp.status_code == 200:
            print(f"[成功] 已将文案写回飞书记录: {record_id}")
        else:
            print(f"[失败] 写回飞书失败, 状态码:{resp.status_code}, 详情:{resp.text}")


def process_video_task(record_id: str, video_url: str):
    task_id = str(uuid.uuid4())
    temp_video = f"video_{task_id}.mp4"
    temp_audio = f"audio_{task_id}.wav"

    try:
        print(f"\n--- 开始处理任务 | 记录ID: {record_id} ---")

        print(f"[1/4] 正在解析输入内容...")
        found_urls = re.findall(r'https?://[^\s\)]+', video_url)
        if not found_urls:
            print(f"[跳过] 未找到有效链接: {video_url}")
            return

        pure_url = found_urls[0]
        print(f"目标链接: {pure_url[:60]}...")

        with httpx.Client(timeout=30.0) as client:
            resp = client.post(
                "https://v3.alapi.cn/api/video/url",
                json={"token": ALAPI_TOKEN, "url": pure_url}
            )
            res_data = resp.json()

            if res_data.get("code") != 200:
                print(f"DEBUG: ALAPI 返回: {res_data}")
                raise Exception(f"ALAPI 解析失败: {res_data.get('msg')} (代码: {res_data.get('code')})")

            data = res_data.get("data", {})
            direct_url = data.get("video_url") or data.get("url")

            if not direct_url:
                raise Exception("未能从接口获取到视频直链")

            print(f"解析成功，开始下载...")

        print(f"[2/4] 正在下载视频并转换音频...")
        with httpx.Client(timeout=60.0, follow_redirects=True) as client:
            resp = client.get(direct_url)
            if resp.status_code != 200:
                raise Exception(f"视频下载失败，状态码: {resp.status_code}")
            with open(temp_video, "wb") as f:
                f.write(resp.content)

        video_clip = VideoFileClip(temp_video)
        video_clip.audio.write_audiofile(temp_audio, logger=None)
        video_clip.close()
        print("音频提取完成")

        print(f"[3/4] 正在使用 Whisper AI 转录语音...")
        segments, _ = model.transcribe(temp_audio, beam_size=5)
        full_text = "".join([segment.text for segment in segments]).strip()
        if not full_text:
            full_text = "[系统提示：未检测到语音内容]"
        print(f"转录完成，字数: {len(full_text)}")

        print(f"[4/4] 正在同步至飞书多维表格...")
        asyncio.run(update_feishu_record(record_id, full_text))

    except Exception as e:
        print(f"[错误] 任务执行失败: {str(e)}")
    finally:
        print("清理临时文件...")
        for f in [temp_video, temp_audio]:
            if os.path.exists(f):
                try:
                    os.remove(f)
                except:
                    pass
        print(f"--- 任务结束 | 记录ID: {record_id} ---\n")


@app.post("/webhook")
async def feishu_webhook(request: Request, background_tasks: BackgroundTasks):
    try:
        data = await request.json()

        # Challenge 验证
        if data.get("type") == "url_verification" or "challenge" in data:
            return {"challenge": data.get("challenge")}

        # Token 校验
        incoming_token = data.get("header", {}).get("token") or data.get("token")
        if incoming_token != VERIFICATION_TOKEN:
            print("[安全警告] Token 不匹配")
            return {"error": "invalid token"}

        # 情况一：多维表格自动化触发
        record_id = data.get("record_id")
        video_url = data.get("video_url")
        if record_id and video_url:
            print(f"[Webhook] 多维表格触发，Record: {record_id}")
            background_tasks.add_task(process_video_task, record_id, video_url)
            return {"status": "processing"}

        # 情况二：机器人收到私聊消息
        event = data.get("event", {})
        message = event.get("message", {})
        msg_type = message.get("message_type", "")  # 注意是 message_type

        if msg_type == "text":
            content = json.loads(message.get("content", "{}"))
            text = content.get("text", "").strip()
            found_urls = re.findall(r'https?://[^\s\)]+', text)
            if found_urls:
                print(f"[机器人] 收到链接消息，准备写入表格: {text[:60]}")
                record_id = await add_feishu_record(text)
                if record_id:
                    background_tasks.add_task(process_video_task, record_id, text)
                return {"status": "ok"}

        print(f"[Webhook] 忽略无效数据: {data}")
        return {"status": "ignored"}

    except Exception as e:
        print(f"[Webhook 错误] 处理失败: {e}")
        return {"error": str(e)}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
