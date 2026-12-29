# -*- coding: utf-8 -*-
"""输出字段定义：key -> 中文列名、默认是否保留、列宽。

用户可在界面「字段设置（自定义保留）」中勾选要保留/导出的列，
勾选结果保存在程序目录的 sanlei_query_config.json 中。
"""

# (字段key, 中文列名, 默认保留, 默认列宽像素)
FIELDS = [
    # ---- 名单与查询过程信息 ----
    ("list_seq",             "名单序号",                       True,  68),
    ("input_name",           "名单姓名",                       True,  88),
    ("input_id",             "名单身份证号",                   True,  172),
    ("query_status",         "查询状态",                       True,  96),
    # ---- 证书/人员信息（来自住建部平台） ----
    ("xm",                   "姓名",                           True,  88),
    ("xb",                   "性别",                           True,  52),
    ("sfzjlx",               "身份证件类型",                   False, 108),
    ("sfzjhm",               "身份证件号码",                   True,  172),
    ("aqscglrylx",           "安全生产管理人员类型",           True,  200),
    ("szqymc",               "所在企业名称",                   True,  230),
    ("szqytyshxydm",         "所在企业统一社会信用代码",       True,  186),
    ("aqsckhhgzsbh",         "考核合格证书编号",               True,  224),
    ("zszt",                 "证书状态",                       True,  74),
    ("certstatusdescription","证书状态描述",                   False, 120),
    ("zw",                   "职务",                           True,  128),
    ("khjg",                 "发证机关",                       True,  196),
    ("issueddate",           "初次领证日期",                   True,  106),
    ("fzrq",                 "发证日期",                       True,  96),
    ("yxqksrq",              "有效期起始日期",                 True,  106),
    ("yxqjsrq",              "有效期结束日期",                 True,  106),
    # ---- 附加信息（默认不显示，可勾选保留） ----
    ("isdz",                 "国家标准电子证照",               False, 110),
    ("iskq",                 "其他标识(iskq)",                 False, 96),
    ("aqscglindex",          "列表内序号(aqscglindex)",        False, 150),
    ("rowguid",              "数据标识(rowguid)",              False, 270),
    ("query_time",           "查询时间",                       False, 150),
    ("remark",               "备注",                           False, 200),
]

FIELD_KEYS = [f[0] for f in FIELDS]
FIELD_LABELS = {f[0]: f[1] for f in FIELDS}
FIELD_WIDTHS = {f[0]: f[3] for f in FIELDS}
DEFAULT_SELECTED = [f[0] for f in FIELDS if f[2]]

# 导出 Excel 时自动换行的列
WRAP_KEYS = {"szqymc", "khjg", "aqscglrylx", "aqsckhhgzsbh", "zw", "remark", "certstatusdescription"}
