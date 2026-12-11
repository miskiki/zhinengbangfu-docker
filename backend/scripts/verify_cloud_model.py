"""Verify a saved cloud profile through both supported protocols without switching active models.

对已保存的 spark-x2.6 对话模型档案分别用 OpenAI 兼容与 Anthropic 兼容两种协议各发一次
普通与流式请求，验证连通性；全程不提交事务，因此不会切换当前生效模型或改动凭据。
"""

import argparse
import asyncio
from types import SimpleNamespace

from sqlalchemy import select

from app.infrastructure.db.models import ModelProfile
from app.infrastructure.db.session import AsyncSessionLocal
from app.infrastructure.models.gateway import ModelGateway
from app.infrastructure.models.protocols import connection_error


async def verify(profile_id):
    """按 profile_id 读取已保存模型档案，依次用两种协议做普通与流式连通性验证，失败即抛出异常。"""
    async with AsyncSessionLocal() as db:
        saved = (await db.execute(select(ModelProfile).where(
            ModelProfile.profile_id == profile_id
        ))).scalars().one()
        if saved.role != "chat":
            # 该脚本只针对对话模型，嵌入/重排档案的验证方式不同
            raise ValueError("Choose a chat model profile")
        profile = SimpleNamespace(
            endpoint_url=saved.endpoint_url, model_name=saved.model_name, role=saved.role,
            profile_id=saved.profile_id, status=saved.status,
            # 校验时强制关闭思考模式并放宽超时到 60 秒，避免慢响应被误判成不可用
            capability_json={**(saved.capability_json or {}), "disable_thinking": True, "timeout_sec": 60},
        )
        model = saved.model_name
        if model != "spark-x2.6":
            # 下面的两套端点地址是按 spark-x2.6 写死的，换其它模型需同步调整验证方式
            raise ValueError("This verification is for spark-x2.6")

        class VerificationGateway(ModelGateway):
            """仅用于本次校验的网关子类，固定返回被测档案而不读取数据库中的活动配置。"""

            @classmethod
            async def get_profiles(cls, db):
                """返回只含 chat 角色的假档案字典，让父类调用链使用待验证的 endpoint。"""
                return {"chat": profile}

        for endpoint in (
            "https://maas-api.cn-huabei-1.xf-yun.com/v2/chat/completions",
            "https://maas-api.cn-huabei-1.xf-yun.com/anthropic/v1/messages",
        ):
            profile.endpoint_url = endpoint
            profile.capability_json = {**profile.capability_json, "protocol": "auto"}
            messages = [{"role": "system", "content": "简短回答。"},
                        {"role": "user", "content": "仅回复 OK"}]
            plain = await VerificationGateway.chat_messages(None, messages=messages, max_tokens=128)
            if not plain:
                # 网关失败时会把原因写入 last_error，这里优先透出该信息便于定位
                raise RuntimeError(profile.capability_json.get("last_error", "No reply"))
            chunks = [chunk async for chunk in VerificationGateway.chat_messages_stream(
                None, messages=messages, max_tokens=128
            )]
            if not chunks or any(chunk is None for chunk in chunks) or profile.status != "READY":
                # 流式返回空块、含空内容或状态未置 READY，都视为该协议不可用
                raise RuntimeError(profile.capability_json.get("last_error", "No stream reply"))
            print(f"PASS {endpoint} model={model} plain_chars={len(plain)} stream_chunks={len(chunks)}")
        # No commit is issued, so active selection and credentials remain as configured.


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile-id", required=True)
    try:
        asyncio.run(verify(parser.parse_args().profile_id))
    except Exception as exc:
        # 运行时错误已是可读信息直接输出；其它异常统一转成连接错误描述，避免刷出长堆栈
        detail = str(exc) if isinstance(exc, RuntimeError) else connection_error(exc)
        print(f"FAIL {detail}")
        raise SystemExit(1)
