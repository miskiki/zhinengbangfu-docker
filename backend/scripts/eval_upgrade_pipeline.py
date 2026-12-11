"""Three-Version Household-by-Household Comparison & 50-Household Batch Acceptance Evaluator.

Compares:
  1) 现版规则优先口径（跳过标准档案模型理解 + 2,000字硬截断 + 固定词直接过滤 + 无模型逐条条款核验）
  2) 模型主导版（有实质家庭叙述默认进主模型 + 长材料分段核对 + 按需求多路向量检索 + 词表转筛查线索 + 政策条款逐条证据核验）
  3) 全模型离线版（三模型全故障/离线回退，依靠已知事实、扩充意图线索、已审核规则与双边证据模板独立出表）

Run from repo root:
    python backend/scripts/eval_upgrade_pipeline.py

本脚本用于离线评测：在模拟模型网关下逐户对比三种推荐口径的漏荐与双边依据率，
并批量运行 50 户名单统计模型调用、重复推荐与耗时，全程不依赖真实模型服务。
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path
from time import perf_counter
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "tests"))

from app.domain.matching.recommender_service import (  # noqa: E402
    BatchFamilyInput,
    BatchRecommendationRequest,
    run_batch_recommendations,
)
from app.infrastructure.db.session import SyncToAsyncSessionAdapter  # noqa: E402
from test_agent_and_batch import _make_test_db  # noqa: E402
from test_upgrade_pipeline import _seed_upgrade_catalog  # noqa: E402


def _load_50_families() -> list[dict]:
    """读取前端控制台维护的 families.json 样本；文件不存在时退回内置 50 户仿真数据，保证脚本可独立运行。"""
    path = ROOT.parent / "batch-api-console" / "src" / "data" / "families.json"
    if not path.exists():
        # 样本文件缺失时用合成数据兜底，避免评测因环境缺文件直接中断
        return [
            {
                "family_id": f"SIM-{i:03d}",
                "family_name": f"仿真户{i}",
                "region": "莲花县",
                "identities": ["脱贫户/脱贫人口"] if i % 2 == 0 else [],
                "has_medical_need": True,
                "raw_text": f"莲花县脱贫户，家庭{i}患大病住院",
            }
            for i in range(1, 51)
        ]
    return json.loads(path.read_text(encoding="utf-8"))


def _to_batch_inputs(raw_fams: list[dict]) -> list[BatchFamilyInput]:
    """把原始家庭字典转换成批量推荐入参，统一地区为莲花县，并兼容 archive_text 与 raw_text 两种文本字段。"""
    out = []
    for f in raw_fams:
        out.append(BatchFamilyInput(
            family_id=f["family_id"],
            family_name=f.get("family_name"),
            region="莲花县",
            surveys=f.get("surveys") or [],
            family_resources=f.get("family_resources"),
            raw_text=(f.get("archive_text") or f.get("raw_text") or "").replace(f.get("region") or "", "莲花县"),
        ))
    return out


def _build_reviewed_benchmark_families() -> list[dict[str, Any]]:
    """构造人工复核的典型对比家庭样本（覆盖长档案末尾事实、多人属性防串、换表述无固定词召回、双边证据与待核实单问题）。"""
    # 37 条随访台账用于把关键事实推到 2000 字之后，专门检验长档案末尾信息是否被截断丢失
    padding = "\n".join(
        f"第{i:02d}次常态化入户随访台账：生产生活平稳，住房与饮水安全持续达标，家庭卫生整洁，政策宣传到位。"
        for i in range(1, 38)
    )
    return [
        {
            "family_id": "REV-01",
            "family_name": "张老汉户（长档案末尾事实+多人隔离+换表述考证）",
            "expected_items": {"PM_MED_CORE", "PM_SKILL_CERT"},
            "expected_leads": {"PM_PUB_JOB"},
            "raw_text": (
                "萍乡市-莲花县-神泉乡\n"
                "一、家庭基本情况：\n"
                "该户为脱贫户，全家共3口人。\n"
                "张老汉,户主，61岁，普通劳动力，参加城乡居民基本医疗保险。\n"
                "李秀英,之妻，58岁，弱劳动力，参加城乡居民基本医疗保险。\n"
                "张小强,之子，24岁，普通劳动力，未在校，参加城乡居民基本医疗保险。\n"
                "二、日常随访记录：\n"
                f"{padding}\n"
                "三、入户核查补充说明（位于2100字之后）：\n"
                "1. 户主本人张老汉上月突发大病住院手术，医疗自付费用高。\n"
                "2. 儿子张小强今年刚考下电工上岗等级本本，交了考试报名费想看能不能报销。\n"
                "3. 妻子李秀英身体弱出不了远门，想在村里谋个看山巡林或打扫村道卫生的差事。"
            ),
        },
        {
            "family_id": "REV-02",
            "family_name": "刘建国户（换表述看林子扫地+待核实低保或特困身份）",
            "expected_items": {"PM_SEM_ONLY", "PM_PUBLIC_HEALTH"},
            "expected_leads": {"PM_DIBAO_CNTY", "PM_TEKUN", "PM_PUB_JOB"},
            "raw_text": (
                "家住莲花县良坊镇，脱贫户，全家2口人。\n"
                "刘建国，户主，63岁，半劳动力，平时在家照顾老伴，想在村里寻个巡山看林子或扫马路的活干补贴家用。\n"
                "王桂芳，之妻，60岁，慢性病常年吃药，听说家里正在申报低保或特困待遇还没批下来。"
            ),
        },
        {
            "family_id": "REV-03",
            "family_name": "陈卫东户（长档案末尾交代大病与考取焊工等级本本）",
            "expected_items": {"PM_MED_CORE", "PM_SKILL_CERT"},
            "expected_leads": set(),
            "raw_text": (
                "萍乡市-莲花县-琴亭镇\n"
                "一、家庭基本情况：\n"
                "该户为防止返贫监测对象，全家共2口人。\n"
                "陈卫东,户主，54岁，弱劳动力，参加城乡居民基本医疗保险。\n"
                "陈浩,之子，22岁，普通劳动力，未在校，参加城乡居民基本医疗保险。\n"
                "二、跟踪走访记录：\n"
                f"{padding}\n"
                "三、家庭近况补充（位于2100字之后）：\n"
                "户主陈卫东近期因重症住院治疗花费较大；儿子陈浩初次参加焊工等级考试拿到了上岗本本，咨询报名鉴定费用补贴。"
            ),
        },
    ]


async def _simulate_legacy_rule_first_on_family(db, fam_dict: dict[str, Any]) -> dict[str, Any]:
    """
    模拟旧版规则优先口径：
    1) 标准档案（含“一、家庭基本情况”且解析出成员）直接跳过主模型，且文本硬截断在 [:2000]；
    2) 固定词表直接过滤（无“技能/鉴定/证书/培训/职业资格”直接丢弃技能鉴定，无“公益性岗位/公益岗/护林员/保洁员”直接丢弃公益岗）；
    3) 无主模型政策条款逐条证据核验。
    """
    # 旧版口径固定截断到 2000 字，长档案末尾的事实会直接丢失，这里刻意保留以复现该缺陷
    raw_truncated = (fam_dict["raw_text"] or "")[:2000]
    is_std_archive = "一、家庭基本情况" in raw_truncated
    res = await run_batch_recommendations(
        db,
        BatchRecommendationRequest(
            request_id=f"LEGACY_{fam_dict['family_id']}",
            families=[BatchFamilyInput(
                family_id=fam_dict["family_id"],
                family_name=fam_dict["family_name"],
                region="莲花县",
                raw_text=raw_truncated,
            )],
        ),
        use_chat_extract=not is_std_archive,
        use_online_embedding=True,
        use_online_rerank=True,
        use_chat_attribution=False,
        use_clause_verify=False,
    )
    r = res.results[0]
    # Apply legacy fixed-word drops and strip dual-evidence formatting
    # 旧版按固定词表直接丢弃措施，并抹掉“家庭依据”以模拟当时缺失双边证据
    legacy_items = []
    for it in r.items:
        if "技能鉴定" in it.measure_title and not re.search(r"技能|鉴定|证书|培训|职业资格", raw_truncated):
            continue
        if "公益性岗位" in it.measure_title and not re.search(r"公益性岗位|公益岗|护林员|保洁员", raw_truncated):
            continue
        it.matched_reasons = [mr for mr in it.matched_reasons if "家庭依据：" not in mr]
        legacy_items.append(it)
    legacy_leads = []
    for ld in r.policy_leads:
        if "技能鉴定" in ld.measure_title and not re.search(r"技能|鉴定|证书|培训|职业资格", raw_truncated):
            continue
        if "公益性岗位" in ld.measure_title and not re.search(r"公益性岗位|公益岗|护林员|保洁员", raw_truncated):
            continue
        ld.matched_reasons = [mr for mr in ld.matched_reasons if "家庭依据：" not in mr]
        legacy_leads.append(ld)
    return {
        "items": [it.measure_id for it in legacy_items],
        "leads": [ld.measure_id for ld in legacy_leads],
        "dual_evidence_rate": 0.0,
        "chat_extract": "SKIPPED_STANDARD_ARCHIVE" if is_std_archive else "CALLED_TRUNCATED_2000",
    }


async def main() -> None:
    """评测主流程：依次执行人工复核样本的三版本逐户对比与 50 户批量评测，结束后释放数据库引擎。"""
    # 最多取前 50 户，样本文件不足时按实际数量评测，不补造数据
    raw_50 = _load_50_families()[:50]
    fam_inputs = _to_batch_inputs(raw_50)
    reviewed_cases = _build_reviewed_benchmark_families()

    engine, factory = _make_test_db()
    async with SyncToAsyncSessionAdapter(factory()) as db:
        await _seed_upgrade_catalog(db)

    async def mock_embed(db, texts, profile=None):
        """按关键词返回固定的四维模拟向量，用于在无真实嵌入模型时稳定复现检索结果。"""
        vecs = []
        for t in texts:
            if any(k in t for k in ("技能鉴定", "电工", "焊工", "本本", "职业资格")):
                vecs.append([0.05, 0.05, 0.1, 0.96])
            elif any(k in t for k in ("公益性岗位", "护林员", "保洁员", "看山", "看林子", "扫马路")):
                vecs.append([0.1, 0.1, 0.88, 0.45])
            elif any(k in t for k in ("低保", "特困")):
                vecs.append([0.1, 0.88, 0.1, 0.0])
            else:
                vecs.append([0.90, 0.15, 0.0, 0.0])
        return vecs

    async def mock_rerank(db, query, docs):
        """按文档原始顺序生成递减的模拟相关度分数，保证重排结果可预测。"""
        return [1.0 - idx * 0.04 for idx in range(len(docs))], "ONLINE_RERANKER:eval-mock"

    async def mock_chat(db, *, messages, **kwargs):
        """按系统提示词区分档案理解与条款核验两类调用，返回构造好的 JSON 或固定文本，替代真实大模型。"""
        sys_p = messages[0]["content"]
        user_p = messages[1]["content"]
        if "家庭档案深度理解与需求分析助手" in sys_p or "家庭事实核对抽取助手" in sys_p:
            has_med = any(k in user_p for k in ("大病", "重症", "住院", "手术", "慢性病"))
            ambig = ["低保对象", "特困人员"] if "低保或特困" in user_p else []
            intents = []
            resolved = []
            members = []
            if any(k in user_p for k in ("电工", "焊工", "本本", "技能")):
                intents.append("SKILL_ASSESSMENT")
                resolved.append({
                    "need_category": "就业帮扶",
                    "problem": "成员考取技能等级本本申请职业技能鉴定补贴",
                    "willingness": "EXPLICIT",
                    "member": "之子",
                    "query": "职业技能鉴定补贴 初次鉴定 职业资格证书",
                    "evidence": "今年刚考下上岗等级本本",
                })
            if any(k in user_p for k in ("看山", "看林子", "打扫", "扫马路", "差事")):
                intents.append("PUBLIC_JOB")
                resolved.append({
                    "need_category": "公益岗位帮扶",
                    "problem": "弱半劳动力想在村里就近安置护林员或保洁员公益性岗位",
                    "willingness": "EXPLICIT",
                    "member": "家庭弱半劳动力成员",
                    "query": "乡村公益性岗位 护林员 保洁员 就近安置",
                    "evidence": "想在村里谋个看山巡林或打扫卫生的差事",
                })
            if has_med:
                intents.append("MEDICAL_AID")
                resolved.append({
                    "need_category": "健康帮扶",
                    "problem": "成员患重病住院医疗费用报销",
                    "willingness": "EXPLICIT",
                    "member": "户主",
                    "query": "城乡居民大病保险 住院医疗费用报销",
                    "evidence": "突发重症住院治疗",
                })
            if "张小强" in user_p and "电工" in user_p:
                members.append({
                    "role_name": "张小强（之子）",
                    "age": 24,
                    "is_student": False,
                    "first_skill_assessment": True,
                    "skill_assessment_certificate": True,
                    "evidence": "儿子张小强今年刚考下电工上岗等级本本",
                })
            if "陈浩" in user_p and "焊工" in user_p:
                members.append({
                    "role_name": "陈浩（之子）",
                    "age": 22,
                    "is_student": False,
                    "first_skill_assessment": True,
                    "skill_assessment_certificate": True,
                    "evidence": "儿子陈浩初次参加焊工等级考试拿到了上岗本本",
                })
            if "张老汉" in user_p and "住院" in user_p:
                members.append({
                    "role_name": "张老汉（户主）",
                    "age": 61,
                    "health_tags": ["患有大病"],
                    "evidence": "户主本人张老汉上月突发大病住院手术",
                })
            if "陈卫东" in user_p and "住院" in user_p:
                members.append({
                    "role_name": "陈卫东（户主）",
                    "age": 54,
                    "health_tags": ["患有大病"],
                    "evidence": "户主陈卫东近期因重症住院治疗花费较大",
                })
            return json.dumps({
                "region": "莲花县",
                "confirmed_identities": ["脱贫户/脱贫人口"] if "脱贫" in user_p else (["监测对象(防止返贫致贫对象)"] if "监测" in user_p else []),
                "ambiguous_identities": ambig,
                "has_medical_need": has_med,
                "uncertain_needs": [r["need_category"] for r in resolved],
                "intent_signals": intents,
                "resolved_needs": resolved,
                "conflicts": [],
                "evidence": {},
                "members": members,
            }, ensure_ascii=False)

        if "政策条款逐条证据核验专家" in sys_p:
            vers = []
            if "PM_MED_CORE" in user_p and any(k in user_p for k in ("住院", "大病", "重症")):
                ben = "张老汉（户主）" if "张老汉" in user_p else ("陈卫东（户主）" if "陈卫东" in user_p else "户主")
                vers.append({
                    "measure_id": "PM_MED_CORE",
                    "verdict": "ELIGIBLE",
                    "beneficiary_member": ben,
                    "household_evidence": f"{ben}突发重症住院治疗，医疗费用较高",
                    "policy_clause_evidence": "患大病住院医疗费用较高人员，合规费用分段按65%以上报销",
                    "missing_condition_question": "",
                })
            if "PM_SKILL_CERT" in user_p and any(k in user_p for k in ("电工", "焊工", "本本", "SKILL_ASSESSMENT")):
                ben = "张小强（之子）" if "张小强" in user_p else ("陈浩（之子）" if "陈浩" in user_p else "之子")
                vers.append({
                    "measure_id": "PM_SKILL_CERT",
                    "verdict": "ELIGIBLE",
                    "beneficiary_member": ben,
                    "household_evidence": f"{ben}初次参加技能考试考取上岗等级本本并缴纳报名费",
                    "policy_clause_evidence": "五类人员参加初次职业技能鉴定并取得职业资格证书（不含职业院校在校生）",
                    "missing_condition_question": "",
                })
            if "PM_PUB_JOB" in user_p and any(k in user_p for k in ("看山", "看林子", "扫马路", "PUBLIC_JOB")):
                ben = "李秀英（之妻）" if "李秀英" in user_p else ("刘建国（户主）" if "刘建国" in user_p else "家庭成员")
                vers.append({
                    "measure_id": "PM_PUB_JOB",
                    "verdict": "NEEDS_VERIFICATION",
                    "beneficiary_member": ben,
                    "household_evidence": f"{ben}弱/半劳动力无法外出，想在村里谋个看山巡林或打扫卫生的差事",
                    "policy_clause_evidence": "有就业意愿但无法外出、符合乡村保洁员或护林员等公益性岗位条件",
                    "missing_condition_question": f"请核实本村当前是否有空缺的乡村公益性岗位（护林员/保洁员）可供{ben}安置？",
                })
            return json.dumps({"verifications": vers}, ensure_ascii=False)

        # 非档案理解、非条款核验的其它模型调用（如归因总结）统一返回固定话术，保证离线评测可复现
        return "结合该户家庭成员实际情况与政策原文条款核对，建议优先办理上述符合条件的帮扶措施。"

    try:
        # Part 1: Three-Version Household-by-Household Comparison on Reviewed Cases
        print("=== Part 1: 人工复核样本三版本逐户对比（现版规则优先 vs 模型主导版 vs 全模型离线版） ===")
        with (
            patch("app.infrastructure.models.gateway.ModelGateway.embed_candidates", side_effect=mock_embed),
            patch("app.infrastructure.models.gateway.ModelGateway.rerank_candidates", side_effect=mock_rerank),
            patch("app.infrastructure.models.gateway.ModelGateway.chat_messages", side_effect=mock_chat),
        ):
            for case in reviewed_cases:
                # 每个版本各开一个独立会话，避免上一轮的事务状态影响下一版本结果
                async with SyncToAsyncSessionAdapter(factory()) as db:
                    leg = await _simulate_legacy_rule_first_on_family(db, case)
                async with SyncToAsyncSessionAdapter(factory()) as db:
                    mod_res = await run_batch_recommendations(
                        db,
                        BatchRecommendationRequest(
                            request_id=f"MOD_{case['family_id']}",
                            families=[BatchFamilyInput(
                                family_id=case["family_id"],
                                family_name=case["family_name"],
                                region="莲花县",
                                raw_text=case["raw_text"],
                            )],
                        ),
                        use_chat_extract=True,
                        use_online_embedding=True,
                        use_online_rerank=True,
                        use_chat_attribution=True,
                        use_clause_verify=True,
                    )
                    mod_r = mod_res.results[0]
                async with SyncToAsyncSessionAdapter(factory()) as db:
                    off_res = await run_batch_recommendations(
                        db,
                        BatchRecommendationRequest(
                            request_id=f"OFF_{case['family_id']}",
                            families=[BatchFamilyInput(
                                family_id=case["family_id"],
                                family_name=case["family_name"],
                                region="莲花县",
                                raw_text=case["raw_text"],
                            )],
                        ),
                        use_chat_extract=False,
                        use_online_embedding=False,
                        use_online_rerank=False,
                        use_chat_attribution=False,
                        use_clause_verify=False,
                    )
                    off_r = off_res.results[0]

                exp_all = case["expected_items"] | case["expected_leads"]
                # 期望项包含正式推荐与线索两类，对比时合并计算漏荐
                leg_found = set(leg["items"]) | set(leg["leads"])
                mod_found = {it.measure_id for it in mod_r.items} | {ld.measure_id for ld in mod_r.policy_leads}
                off_found = {it.measure_id for it in off_r.items} | {ld.measure_id for ld in off_r.policy_leads}

                mod_rows = [*mod_r.items, *mod_r.policy_leads]
                mod_ev_cnt = sum(1 for r in mod_rows if any("家庭依据：" in mr and "政策条款：" in mr for mr in r.matched_reasons))
                off_rows = [*off_r.items, *off_r.policy_leads]
                off_ev_cnt = sum(1 for r in off_rows if any("家庭依据：" in mr and "政策条款：" in mr for mr in r.matched_reasons))

                print(f"\n[{case['family_id']}] {case['family_name']}")
                print(f"  - 现版规则优先: items={leg['items']} leads={leg['leads']} 漏荐={sorted(exp_all - leg_found)} 双边依据率=0/{len(leg_found)}")
                print(
                    f"  - 模型主导版  : items={[i.measure_id for i in mod_r.items]} leads={[l.measure_id for l in mod_r.policy_leads]} "
                    f"漏荐={sorted(exp_all - mod_found)} 双边依据率={mod_ev_cnt}/{len(mod_rows)} "
                    f"models={mod_r.pipeline_trace['models_used']}"
                )
                print(
                    f"  - 全模型离线版: items={[i.measure_id for i in off_r.items]} leads={[l.measure_id for l in off_r.policy_leads]} "
                    f"漏荐={sorted(exp_all - off_found)} 双边依据率={off_ev_cnt}/{len(off_rows)}"
                )

        # Part 2: 50-Household Batch Evaluation (20 + 20 + 10) across Model-Led vs All-Offline
        print("\n=== Part 2: 50 户批量名单（20+20+10）模型调用、双边依据率与耗时对比 ===")
        with (
            patch("app.infrastructure.models.gateway.ModelGateway.embed_candidates", side_effect=mock_embed),
            patch("app.infrastructure.models.gateway.ModelGateway.rerank_candidates", side_effect=mock_rerank),
            patch("app.infrastructure.models.gateway.ModelGateway.chat_messages", side_effect=mock_chat),
        ):
            for mode_name, flags in (
                ("MODEL_LED_ALL_ON", dict(use_chat_extract=True, use_online_embedding=True, use_online_rerank=True, use_chat_attribution=True, use_clause_verify=True)),
                ("ALL_MODELS_OFFLINE", dict(use_chat_extract=False, use_online_embedding=False, use_online_rerank=False, use_chat_attribution=False, use_clause_verify=False)),
            ):
                t0 = perf_counter()
                all_res = []
                for idx, start in enumerate((0, 20, 40), start=1):
                    # 按 20+20+10 切块，最后一块不足 20 户由切片自动截断
                    async with SyncToAsyncSessionAdapter(factory()) as db:
                        chunk_res = await run_batch_recommendations(
                            db,
                            BatchRecommendationRequest(
                                request_id=f"B50_{mode_name}_{idx}",
                                batch_task_id=f"TASK_50_{mode_name}",
                                batch_chunk_index=idx,
                                batch_chunk_total=3,
                                families=fam_inputs[start:start + 20],
                            ),
                            **flags,
                        )
                        all_res.extend(chunk_res.results)
                elapsed_ms = (perf_counter() - t0) * 1000
                model_totals: dict[str, dict[str, int]] = {}
                total_items = 0
                total_leads = 0
                dual_ev_items = 0
                dup_measures = 0
                for r in all_res:
                    m_ids = [it.measure_id for it in r.items]
                    dup_measures += len(m_ids) - len(set(m_ids))
                    total_items += len(r.items)
                    total_leads += len(r.policy_leads)
                    for row in [*r.items, *r.policy_leads]:
                        if any("家庭依据：" in mr and "政策条款：" in mr for mr in row.matched_reasons):
                            dual_ev_items += 1
                    for role_k, status_v in ((r.pipeline_trace or {}).get("models_used") or {}).items():
                        model_totals.setdefault(role_k, {})
                        model_totals[role_k][status_v] = model_totals[role_k].get(status_v, 0) + 1
                print(
                    f"  mode={mode_name:18s} matched={sum(r.status_code == 0 for r in all_res)}/50 "
                    f"items={total_items:3d} leads={total_leads:3d} dup={dup_measures} "
                    f"dual_evidence={dual_ev_items}/{total_items + total_leads} elapsed_ms={elapsed_ms:.1f}\n"
                    f"    models_used={model_totals}"
                )
    finally:
        # 即使评测中途抛错也要释放连接池，防止进程挂住不退出
        engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
