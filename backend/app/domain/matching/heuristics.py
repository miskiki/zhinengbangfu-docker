"""匹配域启发式阈值统一常量。

中文说明：
本模块只存放“粗筛/排除”用的经验阈值，**不是政策制度标准**。
这些数值此前散落在 recommendations / recommender_service / policy_conditions 中，
既无法统一调整，也容易被误读为官方口径。集中到这里后：
1）业务代码只引用具名常量，不再出现魔法数字；
2）调参只改本文件，避免多处不一致；
3）每个常量都注明用途与性质，便于审计时区分“制度口径”与“工程启发式”。
"""

from __future__ import annotations

# 刚性支出达到该额度（元/年）即视为存在明显支出压力，可作为困难信号。
# 性质：工程启发式，用于粗筛，不作为任何补助的资格线。
RIGID_EXPENSE_DIFFICULTY_YUAN: float = 1000.0

# 人均年收入不高于该值（元）时视为低收入困难信号。
# 性质：工程启发式；江西农村低保标准随年度调整，此处只做粗筛，不替代制度认定。
LOW_INCOME_PER_CAPITA_YUAN: float = 10000.0

# 人均年收入高于该值（元）且无刚性支出时，才可确认为“非困难普通家庭”。
# 性质：工程启发式，用于抑制对普通家庭的泛化推荐。
HIGH_INCOME_PER_CAPITA_YUAN: float = 12000.0

# 无任何救助身份时，人均年收入超过该值（元）不再推荐“倾斜医疗救助”。
# 性质：工程启发式，防止高收入户被推倾斜类政策。
HIGH_INCOME_MEDICAL_EXCLUSION_YUAN: float = 15000.0

# 户内养老金/离退休金单项达到该值（元/年）时，保守视为“疑似有离退休待遇成员”。
# 性质：仅用于避免把退休人员错误推断为居民医保参保人（防御性判断），
# 不作为“是否存在单位离退休人员”的认定依据——该口径无制度依据，不得反向使用。
HIGH_RETIREMENT_PENSION_YUAN: float = 18000.0

# 在线向量命中“可视为语义相关”的最低相似度。
# 性质：工程经验值（当前主力嵌入模型下的召回阈值），调模型/换索引时需要重新标定。
VECTOR_HIT_MIN_SCORE: float = 0.45

# 在线向量得分低于该值时视为“几乎不相关”，用于触发本地向量兜底召回。
VECTOR_WEAK_SCORE: float = 0.05

# 触发兜底召回所需的最小向量家庭样本数（在线/本地各一档），样本太少时兜底容易误判。
VECTOR_FALLBACK_MIN_FAMILIES_ONLINE: int = 12
VECTOR_FALLBACK_MIN_FAMILIES_LOCAL: int = 10

# 对数归一化时，工作向量最大值低于该量级（1e-2）才启用 log 缩放，避免正常分值被压扁。
LOG_SCALE_MAX_WORK: float = 1e-2
