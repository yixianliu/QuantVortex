# 测试 f-string 中 CSS 花括号转义
s = (
    f"""h1{{font-size:20px}} h3{{font-size:15px;color:#8b93a7;margin:22px 0 8px}}
.cards{{display:flex;flex-wrap:wrap;gap:12px;margin:16px 0}}
.card{{background:#1a1d27;border:1px solid #2a2e3a;border-radius:10px;}
"""
)
print(s)
