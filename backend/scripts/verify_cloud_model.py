"""Verify a saved cloud profile through both supported protocols without switching active models."""

import argparse
import asyncio
from types import SimpleNamespace

from sqlalchemy import select

from app.infrastructure.db.models import ModelProfile
from app.infrastructure.db.session import AsyncSessionLocal
from app.infrastructure.models.gateway import ModelGateway
from app.infrastructure.models.protocols import connection_error


async def verify(profile_id):
    async with AsyncSessionLocal() as db:
        saved = (await db.execute(select(ModelProfile).where(
            ModelProfile.profile_id == profile_id
        ))).scalars().one()
        if saved.role != "chat":
            raise ValueError("Choose a chat model profile")
        profile = SimpleNamespace(
            endpoint_url=saved.endpoint_url, model_name=saved.model_name, role=saved.role,
            profile_id=saved.profile_id, status=saved.status,
            capability_json={**(saved.capability_json or {}), "disable_thinking": True, "timeout_sec": 60},
        )
        model = saved.model_name
        if model != "spark-x2.6":
            raise ValueError("This verification is for spark-x2.6")

        class VerificationGateway(ModelGateway):
            @classmethod
            async def get_profiles(cls, db):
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
                raise RuntimeError(profile.capability_json.get("last_error", "No reply"))
            chunks = [chunk async for chunk in VerificationGateway.chat_messages_stream(
                None, messages=messages, max_tokens=128
            )]
            if not chunks or any(chunk is None for chunk in chunks) or profile.status != "READY":
                raise RuntimeError(profile.capability_json.get("last_error", "No stream reply"))
            print(f"PASS {endpoint} model={model} plain_chars={len(plain)} stream_chunks={len(chunks)}")
        # No commit is issued, so active selection and credentials remain as configured.


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile-id", required=True)
    try:
        asyncio.run(verify(parser.parse_args().profile_id))
    except Exception as exc:
        detail = str(exc) if isinstance(exc, RuntimeError) else connection_error(exc)
        print(f"FAIL {detail}")
        raise SystemExit(1)
