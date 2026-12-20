"""
modules/quiz_html.py - Quiz & CBT Test HTML Generator & Visual Template
All HTML/CSS/JS layout and question formatting for generated quiz files lives here.
"""
import html
import json
import re


def _clean_quiz_html_fragment(raw_val) -> str:
    """Strip inline <style> and wrapper <body> tags embedded by ClassX inside question/option/solution HTML."""
    s = str(raw_val or "").strip()
    if not s:
        return ""
    s = re.sub(r"<style\b[^>]*>.*?</style>", "", s, flags=re.I | re.S)
    s = re.sub(r"</?body\b[^>]*>", "", s, flags=re.I)
    return s.strip()


def _normalize_quiz_questions_for_template(
    questions: list[dict], subject_name: str = "", quiz_id: str = ""
) -> list[dict]:
    """Normalize AppX/ClassX question payloads into the exact schema expected by the CBT/Quiz web template."""
    normalized = []
    clean_subject = str(subject_name or "").strip()
    if clean_subject.lower() in ("", "quizzes & tests", "general"):
        clean_subject = ""

    for idx, q in enumerate(questions or [], start=1):
        if not isinstance(q, dict):
            continue
        if str(q.get("deleted") or "0").strip() == "1":
            continue

        q_html = _clean_quiz_html_fragment(
            q.get("question")
            or q.get("question_title")
            or q.get("question_title_eng")
            or q.get("question_text")
            or q.get("ques")
            or q.get("ques_eng")
            or q.get("ques_hindi")
            or q.get("question_eng")
            or q.get("question_hindi")
            or q.get("title")
            or f"Question {idx}"
        )
        prefix_parts = []
        for pre_key in ("directive", "question_heading"):
            pre_html = _clean_quiz_html_fragment(q.get(pre_key) or "")
            if pre_html and pre_html not in q_html:
                prefix_parts.append(f'<div class="q-directive" style="margin-bottom:8px;opacity:0.9;">{pre_html}</div>')
        if prefix_parts:
            q_html = "".join(prefix_parts) + q_html

        for img_k in ("question_image", "image_link_1", "image_link_2", "image_link_3"):
            img_u = str(q.get(img_k) or "").strip()
            if img_u.startswith(("http://", "https://")):
                q_html += f'<div><img src="{html.escape(img_u, quote=True)}" style="max-width:100%;margin-top:8px;border-radius:8px;" /></div>'

        ans_raw = str(
            q.get("answer")
            or q.get("correct_option")
            or q.get("correct_ans")
            or q.get("correct_answer")
            or q.get("right_option")
            or q.get("ans")
            or ""
        ).strip().upper()

        item_out: dict = {
            "id": str(q.get("id") or q.get("question_id") or idx),
            "quiz_id": str(q.get("quiz_id") or q.get("test_id") or quiz_id or ""),
            "question": q_html,
            "solution_text": _clean_quiz_html_fragment(
                q.get("solution_text")
                or q.get("solution")
                or q.get("explanation")
                or q.get("description")
                or ""
            ),
            "solution_image_1": str(q.get("solution_image_1") or q.get("solution_image") or "").strip(),
            "solution_image_2": str(q.get("solution_image_2") or "").strip(),
            "correct_score": str(q.get("positive_marks") or q.get("correct_score") or "1"),
            "negative_score": str(q.get("negative_marks") or q.get("negative_score") or "0"),
        }

        q_subj = str(
            q.get("subject") or q.get("subject_title") or q.get("subject_name") or clean_subject or ""
        ).strip()
        if q_subj:
            item_out["subject"] = q_subj
        q_topic = str(q.get("topic") or q.get("topic_title") or "").strip()
        if q_topic:
            item_out["topic"] = q_topic
        if q.get("section_id"):
            item_out["section_id"] = str(q.get("section_id")).strip()
        if q.get("section_name"):
            item_out["section_name"] = str(q.get("section_name")).strip()

        resolved_ans_num = ""
        raw_opts_list = q.get("options")
        if isinstance(raw_opts_list, list) and raw_opts_list:
            for opt_idx, opt_entry in enumerate(raw_opts_list[:10], start=1):
                if isinstance(opt_entry, dict):
                    opt_val = _clean_quiz_html_fragment(
                        opt_entry.get("text")
                        or opt_entry.get("option")
                        or opt_entry.get("title")
                        or opt_entry.get("value")
                        or ""
                    )
                    opt_img = str(opt_entry.get("image") or opt_entry.get("option_image") or "").strip()
                    if opt_entry.get("is_correct") or opt_entry.get("correct"):
                        resolved_ans_num = str(opt_idx)
                else:
                    opt_val = _clean_quiz_html_fragment(opt_entry)
                    opt_img = ""
                item_out[f"option_{opt_idx}"] = opt_val
                if opt_img.startswith(("http://", "https://")):
                    item_out[f"option_image_{opt_idx}"] = opt_img
        else:
            key_groups = [
                ("option_1", "option1", "option1_text", "opt_1", "opt1", "a", "option_a"),
                ("option_2", "option2", "option2_text", "opt_2", "opt2", "b", "option_b"),
                ("option_3", "option3", "option3_text", "opt_3", "opt3", "c", "option_c"),
                ("option_4", "option4", "option4_text", "opt_4", "opt4", "d", "option_d"),
                ("option_5", "option5", "option5_text", "opt_5", "opt5", "e", "option_e"),
                ("option_6", "option6", "option6_text", "opt_6", "opt6", "f", "option_f"),
                ("option_7", "option7", "option7_text", "opt_7", "opt7", "g", "option_g"),
                ("option_8", "option8", "option8_text", "opt_8", "opt8", "h", "option_h"),
            ]
            for opt_idx, opt_keys in enumerate(key_groups, start=1):
                opt_val = ""
                for k in opt_keys:
                    if q.get(k) not in (None, ""):
                        opt_val = _clean_quiz_html_fragment(q.get(k))
                        break
                opt_img = str(q.get(f"option_image_{opt_idx}") or "").strip()
                if opt_val or opt_img.startswith(("http://", "https://")):
                    item_out[f"option_{opt_idx}"] = opt_val
                    if opt_img.startswith(("http://", "https://")):
                        item_out[f"option_image_{opt_idx}"] = opt_img

        if not resolved_ans_num and ans_raw:
            if ans_raw.isdigit():
                resolved_ans_num = ans_raw
            elif ans_raw.startswith("OPTION_"):
                tail = ans_raw.split("OPTION_", 1)[1].strip()
                resolved_ans_num = tail if tail.isdigit() else (str(ord(tail[0]) - 64) if len(tail) == 1 and "A" <= tail <= "J" else "1")
            elif len(ans_raw) == 1 and "A" <= ans_raw <= "J":
                resolved_ans_num = str(ord(ans_raw) - 64)
        item_out["answer"] = resolved_ans_num or "1"
        normalized.append(item_out)

    return normalized


def build_quiz_html_content(
    quiz_title: str,
    subject_name: str,
    chapter_name: str,
    questions: list[dict],
    duration_minutes: int | None = None,
    quiz_id: str = "",
) -> str:
    """Builds a self-contained Liquid Glass Edition CBT Test & Quiz HTML file."""
    safe_title = html.escape(str(quiz_title or "Quiz"))
    normalized_qs = _normalize_quiz_questions_for_template(questions, subject_name=subject_name or "", quiz_id=quiz_id or "")
    total_seconds = (int(duration_minutes) * 60) if (duration_minutes and int(duration_minutes) > 0) else max(300, len(normalized_qs) * 60)
    test_data_json = (
        json.dumps(normalized_qs, ensure_ascii=False)
        .replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )

    template = r"""<!DOCTYPE html>
<html lang="en" data-theme="light">

<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
    <title>__SAFE_TITLE__</title>

    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=JetBrains+Mono:wght@500;700&display=swap" rel="stylesheet">

    <script>
        window.MathJax = {
            tex: { inlineMath: [['\\(', '\\)']], displayMath: [['\\[', '\\]']] },
            startup: { typeset: false }
        };
    </script>
    <script id="MathJax-script" async src="https://cdn.jsdelivr.net/npm/mathjax@3/es5/tex-mml-chtml.js"></script>

    <style>
        /* ============ APPLE LIQUID GLASS DESIGN TOKENS ============ */
        :root {
            --font-sans: 'Inter', -apple-system, BlinkMacSystemFont, 'SF Pro Display', 'Segoe UI', Roboto, sans-serif;
            --font-mono: 'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, monospace;
            --q-scale: 1;
            --radius-sm: 12px;
            --radius-md: 18px;
            --radius-lg: 26px;
            --radius-pill: 999px;
            --spring: cubic-bezier(0.22, 1, 0.36, 1);
            --glass-blur: blur(24px) saturate(180%);

            /* Semantic Accents */
            --accent: #4f46e5;
            --accent-2: #06b6d4;
            --accent-hover: #4338ca;
            --accent-soft: rgba(79, 70, 229, 0.14);
            --success: #059669;
            --success-bg: rgba(16, 185, 129, 0.14);
            --danger: #e11d48;
            --danger-bg: rgba(244, 63, 94, 0.14);
            --warning: #d97706;
            --warning-bg: rgba(245, 158, 11, 0.16);
            --purple: #7c3aed;
            --purple-bg: rgba(124, 58, 237, 0.14);
        }

        /* Default: Airy Light Liquid Glass */
        [data-theme="light"] {
            --bg-base: #eef4ff;
            --glass-surface: rgba(255, 255, 255, 0.56);
            --glass-elevated: rgba(255, 255, 255, 0.74);
            --glass-solid: rgba(255, 255, 255, 0.94);
            --glass-hover: rgba(255, 255, 255, 0.88);
            --rim-border: rgba(255, 255, 255, 0.85);
            --rim-subtle: rgba(15, 23, 42, 0.08);
            --inner-shine: inset 0 1px 0 rgba(255, 255, 255, 0.92), inset 0 -1px 0 rgba(255, 255, 255, 0.35);
            --shadow: 0 20px 50px rgba(30, 41, 82, 0.10), 0 4px 16px rgba(30, 41, 82, 0.05);
            --text-main: #0f172a;
            --text-muted: #475569;
            --orb-1: rgba(99, 102, 241, 0.36);
            --orb-2: rgba(56, 189, 248, 0.34);
            --orb-3: rgba(192, 132, 252, 0.28);
            --orb-4: rgba(52, 211, 153, 0.18);
        }

        /* Warm Eye-Care Paper Liquid Glass */
        [data-theme="paper"] {
            --bg-base: #f3ead3;
            --glass-surface: rgba(252, 246, 232, 0.68);
            --glass-elevated: rgba(255, 250, 240, 0.80);
            --glass-solid: rgba(252, 247, 235, 0.96);
            --glass-hover: rgba(240, 229, 203, 0.86);
            --rim-border: rgba(255, 252, 244, 0.9);
            --rim-subtle: rgba(120, 92, 52, 0.16);
            --inner-shine: inset 0 1px 0 rgba(255, 255, 255, 0.78), inset 0 -1px 0 rgba(120, 92, 52, 0.08);
            --shadow: 0 18px 44px rgba(82, 58, 24, 0.10);
            --text-main: #2b2113;
            --text-muted: #6e5a3e;
            --accent: #b45309;
            --accent-2: #d97706;
            --accent-hover: #92400e;
            --accent-soft: rgba(180, 83, 9, 0.14);
            --orb-1: rgba(245, 158, 11, 0.20);
            --orb-2: rgba(217, 119, 6, 0.16);
            --orb-3: rgba(251, 191, 36, 0.18);
            --orb-4: rgba(180, 83, 9, 0.10);
        }

        /* ============ BASE & AMBIENT MESH ORBS ============ */
        * {
            box-sizing: border-box;
            margin: 0;
            padding: 0;
            -webkit-tap-highlight-color: transparent;
        }

        html, body {
            height: 100%;
            font-family: var(--font-sans);
            background-color: var(--bg-base);
            color: var(--text-main);
            overflow-x: hidden;
            transition: background-color 0.35s var(--spring), color 0.25s ease;
        }

        body {
            display: flex;
            flex-direction: column;
            position: relative;
        }

        .ambient-canvas {
            position: fixed;
            inset: 0;
            overflow: hidden;
            pointer-events: none;
            z-index: 0;
        }

        .orb {
            position: absolute;
            border-radius: 50%;
            filter: blur(72px);
            will-change: transform;
            animation: drift 20s ease-in-out infinite alternate;
        }
        .orb-1 { width: 46vw; height: 46vw; max-width: 580px; max-height: 580px; top: -14%; left: -10%; background: var(--orb-1); }
        .orb-2 { width: 40vw; height: 40vw; max-width: 500px; max-height: 500px; bottom: -16%; right: -8%; background: var(--orb-2); animation-delay: -7s; animation-duration: 24s; }
        .orb-3 { width: 32vw; height: 32vw; max-width: 400px; max-height: 400px; top: 34%; left: 48%; background: var(--orb-3); animation-delay: -12s; animation-duration: 19s; }
        .orb-4 { width: 26vw; height: 26vw; max-width: 340px; max-height: 340px; bottom: 18%; left: 10%; background: var(--orb-4); animation-delay: -4s; animation-duration: 22s; }

        @keyframes drift {
            0% { transform: translate3d(0, 0, 0) scale(1); }
            50% { transform: translate3d(34px, -26px, 0) scale(1.08); }
            100% { transform: translate3d(-20px, 28px, 0) scale(0.96); }
        }

        .liquid-glass {
            background: var(--glass-surface);
            backdrop-filter: var(--glass-blur);
            -webkit-backdrop-filter: var(--glass-blur);
            border: 1px solid var(--rim-border);
            box-shadow: var(--shadow), var(--inner-shine);
        }

        .glass-tile {
            background: var(--glass-elevated);
            backdrop-filter: blur(18px) saturate(160%);
            -webkit-backdrop-filter: blur(18px) saturate(160%);
            border: 1px solid var(--rim-border);
            box-shadow: var(--inner-shine), 0 6px 20px rgba(15, 23, 42, 0.05);
        }

        .hidden { display: none !important; }
        .flex { display: flex; }
        .flex-col { display: flex; flex-direction: column; }
        .items-center { align-items: center; }
        .justify-between { justify-content: space-between; }
        .gap-2 { gap: 0.5rem; }
        .gap-3 { gap: 0.75rem; }
        .gap-4 { gap: 1rem; }

        ::-webkit-scrollbar { width: 6px; height: 6px; }
        ::-webkit-scrollbar-track { background: transparent; }
        ::-webkit-scrollbar-thumb { background: var(--rim-subtle); border-radius: 99px; }

        /* ============ SPRING PILL BUTTONS ============ */
        button {
            font-family: var(--font-sans);
            padding: 0.58rem 1.1rem;
            border: 1px solid var(--rim-border);
            border-radius: var(--radius-pill);
            cursor: pointer;
            font-weight: 600;
            font-size: 0.85rem;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            gap: 0.42rem;
            transition: transform 0.22s var(--spring), background 0.2s ease, box-shadow 0.22s ease, border-color 0.2s ease;
            color: var(--text-main);
            background: var(--glass-elevated);
            box-shadow: var(--inner-shine);
        }
        button:hover:not(:disabled) { transform: translateY(-1.5px); background: var(--glass-hover); }
        button:active:not(:disabled) { transform: scale(0.95); }
        button:disabled { opacity: 0.42; cursor: not-allowed; }

        .btn-primary {
            background: linear-gradient(135deg, var(--accent), var(--accent-hover));
            color: #ffffff;
            border-color: rgba(255, 255, 255, 0.32);
            box-shadow: 0 8px 22px var(--accent-soft), inset 0 1px 0 rgba(255, 255, 255, 0.35);
        }
        .btn-primary:hover:not(:disabled) { filter: brightness(1.08); background: linear-gradient(135deg, var(--accent), var(--accent-hover)); }

        .btn-success {
            background: linear-gradient(135deg, #10b981, #059669);
            color: #fff;
            border-color: rgba(255, 255, 255, 0.28);
            box-shadow: 0 8px 20px rgba(16, 185, 129, 0.25), inset 0 1px 0 rgba(255, 255, 255, 0.3);
        }
        .btn-warning {
            background: linear-gradient(135deg, #f59e0b, #d97706);
            color: #fff;
            border-color: rgba(255, 255, 255, 0.28);
        }
        .btn-outline-accent {
            background: var(--accent-soft);
            border-color: rgba(79, 70, 229, 0.35);
            color: var(--accent);
        }
        .btn-outline-danger {
            background: var(--danger-bg);
            border-color: rgba(244, 63, 94, 0.35);
            color: var(--danger);
        }
        .icon-btn {
            padding: 0.44rem 0.72rem;
            font-size: 0.8rem;
            min-height: 36px;
        }

        .engine-badge {
            display: inline-flex;
            align-items: center;
            gap: 6px;
            font-size: 0.68rem;
            font-weight: 800;
            letter-spacing: 0.09em;
            text-transform: uppercase;
            padding: 5px 12px;
            border-radius: var(--radius-pill);
            background: var(--accent-soft);
            border: 1px solid var(--rim-border);
            color: var(--accent);
            box-shadow: var(--inner-shine);
        }

        /* Toast */
        #toast-container {
            position: fixed;
            top: 18px;
            left: 50%;
            transform: translateX(-50%);
            z-index: 400;
            display: flex;
            flex-direction: column;
            gap: 8px;
            pointer-events: none;
        }
        .toast {
            background: var(--glass-solid);
            backdrop-filter: blur(20px);
            -webkit-backdrop-filter: blur(20px);
            color: var(--text-main);
            border: 1px solid var(--rim-border);
            box-shadow: var(--shadow);
            padding: 0.68rem 1.35rem;
            border-radius: var(--radius-pill);
            font-size: 0.84rem;
            font-weight: 600;
            animation: popIn 0.28s var(--spring);
        }

        @keyframes popIn {
            from { opacity: 0; transform: translateY(14px) scale(0.97); }
            to { opacity: 1; transform: translateY(0) scale(1); }
        }

        /* ============ 1. START / INSTRUCTION SCREEN ============ */
        #instruction-screen {
            position: fixed;
            inset: 0;
            z-index: 60;
            overflow-y: auto;
            padding: 1.5rem 1rem 3rem;
            display: flex;
            justify-content: center;
            align-items: flex-start;
        }

        .inst-card {
            width: 100%;
            max-width: 960px;
            border-radius: var(--radius-lg);
            overflow: hidden;
            animation: popIn 0.45s var(--spring);
        }

        .inst-header {
            padding: 1.3rem 1.75rem;
            border-bottom: 1px solid var(--rim-subtle);
            display: flex;
            align-items: center;
            justify-content: space-between;
            flex-wrap: wrap;
            gap: 1rem;
        }
        .brand-orb {
            width: 48px;
            height: 48px;
            border-radius: 16px;
            background: linear-gradient(135deg, var(--accent), var(--accent-2));
            display: flex;
            align-items: center;
            justify-content: center;
            color: #fff;
            font-weight: 800;
            font-size: 1.3rem;
            flex-shrink: 0;
            box-shadow: 0 10px 24px var(--accent-soft), inset 0 1px 0 rgba(255, 255, 255, 0.5);
        }
        .inst-title { font-size: 1.18rem; font-weight: 800; letter-spacing: -0.02em; }
        .inst-sub { font-size: 0.8rem; color: var(--text-muted); margin-top: 2px; }

        .inst-body { padding: 1.65rem 1.75rem; display: flex; flex-direction: column; gap: 1.3rem; }

        .bento-stats { display: grid; grid-template-columns: repeat(4, 1fr); gap: 0.9rem; }
        .bento-stat {
            border-radius: var(--radius-md);
            padding: 1.05rem 0.9rem;
            text-align: center;
            transition: transform 0.25s var(--spring);
        }
        .bento-stat:hover { transform: translateY(-3px); }
        .bento-stat .val { font-size: 1.55rem; font-weight: 800; font-family: var(--font-mono); margin-bottom: 0.18rem; }
        .bento-stat .lbl { font-size: 0.7rem; text-transform: uppercase; letter-spacing: 0.08em; color: var(--text-muted); font-weight: 700; }

        .inst-grid { display: grid; grid-template-columns: 1.18fr 0.82fr; gap: 1.15rem; }
        .panel-box { border-radius: var(--radius-md); padding: 1.25rem; }
        .panel-box h3 { font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.08em; color: var(--accent); margin-bottom: 0.85rem; font-weight: 800; }
        .panel-box ol { margin-left: 1.2rem; font-size: 0.87rem; line-height: 1.65; }
        .panel-box li { margin-bottom: 0.42rem; }

        .legend-mini-list { display: grid; grid-template-columns: 1fr 1fr; gap: 0.6rem; margin-top: 0.95rem; }
        .legend-mini-item { display: flex; align-items: center; gap: 0.55rem; font-size: 0.78rem; color: var(--text-muted); font-weight: 600; }

        .input-field {
            width: 100%;
            padding: 0.78rem 1.05rem;
            border-radius: var(--radius-sm);
            border: 1px solid var(--rim-border);
            background: var(--glass-solid);
            color: var(--text-main);
            font-size: 0.94rem;
            font-family: var(--font-sans);
            outline: none;
            box-shadow: var(--inner-shine);
            transition: border-color 0.2s, box-shadow 0.2s;
        }
        .input-field:focus { border-color: var(--accent); box-shadow: 0 0 0 4px var(--accent-soft); }

        .mode-cards { display: grid; grid-template-columns: 1fr 1fr; gap: 0.65rem; margin-top: 0.55rem; }
        .mode-card {
            position: relative;
            cursor: pointer;
            border: 1.5px solid var(--rim-subtle);
            border-radius: var(--radius-sm);
            padding: 0.88rem;
            background: var(--glass-solid);
            transition: all 0.22s var(--spring);
        }
        .mode-card input { position: absolute; opacity: 0; pointer-events: none; }
        .mode-card:hover { transform: translateY(-2px); }
        .mode-card.active {
            border-color: var(--accent);
            background: var(--accent-soft);
            box-shadow: 0 6px 18px var(--accent-soft);
        }
        .mode-card strong { display: block; font-size: 0.88rem; margin-bottom: 0.2rem; }
        .mode-card span { display: block; font-size: 0.73rem; color: var(--text-muted); line-height: 1.35; }

        .tg-cta {
            background: linear-gradient(135deg, rgba(34, 158, 217, 0.14), rgba(99, 102, 241, 0.10));
            border: 1px solid rgba(34, 158, 217, 0.30);
            border-radius: var(--radius-md);
            padding: 1rem 1.25rem;
            display: flex;
            align-items: center;
            justify-content: space-between;
            flex-wrap: wrap;
            gap: 1rem;
        }
        .tg-cta p { font-size: 0.87rem; line-height: 1.48; }
        .tg-btn {
            display: inline-flex;
            align-items: center;
            gap: 7px;
            background: linear-gradient(135deg, #29a9ea, #1a8bc4);
            color: #fff;
            text-decoration: none;
            padding: 0.6rem 1.2rem;
            border-radius: var(--radius-pill);
            font-weight: 700;
            font-size: 0.83rem;
            white-space: nowrap;
            box-shadow: 0 6px 16px rgba(34, 158, 217, 0.26);
        }

        .inst-footer {
            padding: 1.15rem 1.75rem;
            border-top: 1px solid var(--rim-subtle);
            display: flex;
            align-items: center;
            justify-content: space-between;
            flex-wrap: wrap;
            gap: 1rem;
        }
        .agree-label { display: flex; align-items: center; gap: 0.6rem; font-size: 0.87rem; font-weight: 600; cursor: pointer; }
        .agree-label input { width: 18px; height: 18px; accent-color: var(--accent); cursor: pointer; }

        /* ============ 2. WORKSPACE ============ */
        #app-container { height: 100vh; height: 100dvh; display: flex; flex-direction: column; overflow: hidden; position: relative; padding: 0.65rem; gap: 0.65rem; }

        .app-header {
            height: 60px;
            border-radius: var(--radius-pill);
            display: flex;
            align-items: center;
            justify-content: space-between;
            padding: 0 1.1rem;
            gap: 0.75rem;
            flex-shrink: 0;
            z-index: 20;
        }
        .hdr-left { display: flex; align-items: center; gap: 0.65rem; min-width: 0; }
        #test-title { font-weight: 800; font-size: 0.94rem; letter-spacing: -0.01em; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 30vw; }

        .timer-pill {
            display: inline-flex;
            align-items: center;
            gap: 0.45rem;
            background: var(--glass-elevated);
            border: 1px solid var(--rim-border);
            padding: 0.36rem 0.95rem;
            border-radius: var(--radius-pill);
            font-family: var(--font-mono);
            font-weight: 700;
            font-size: 0.92rem;
            letter-spacing: 0.04em;
            box-shadow: var(--inner-shine);
        }
        .timer-pill.low-time { border-color: var(--danger); color: var(--danger); background: var(--danger-bg); animation: pulse 1s infinite; }
        @keyframes pulse { 50% { opacity: 0.6; } }

        .hdr-controls { display: flex; align-items: center; gap: 0.4rem; flex-shrink: 0; }

        .main-body { flex: 1; display: flex; gap: 0.65rem; overflow: hidden; position: relative; }

        .q-pane {
            flex: 1;
            display: flex;
            flex-direction: column;
            min-width: 0;
            overflow: hidden;
            border-radius: var(--radius-lg);
            position: relative;
            z-index: 1;
        }

        .section-bar {
            display: flex;
            align-items: center;
            justify-content: space-between;
            padding: 0.6rem 1.1rem;
            border-bottom: 1px solid var(--rim-subtle);
            gap: 0.75rem;
            flex-shrink: 0;
            overflow-x: auto;
        }
        #section-tabs { display: flex; align-items: center; gap: 0.45rem; overflow-x: auto; }
        .btn-sec-tab {
            padding: 0.34rem 0.9rem;
            border-radius: var(--radius-pill);
            font-size: 0.76rem;
            font-weight: 700;
            border: 1px solid var(--rim-subtle);
            background: var(--glass-elevated);
            color: var(--text-muted);
            white-space: nowrap;
        }
        .btn-sec-tab.active {
            background: linear-gradient(135deg, var(--accent), var(--accent-hover));
            border-color: rgba(255, 255, 255, 0.3);
            color: #fff;
        }

        #quiz-header {
            padding: 0.7rem 1.2rem;
            border-bottom: 1px solid var(--rim-subtle);
            flex-shrink: 0;
        }
        .quiz-progress-track { width: 100%; height: 7px; background: var(--rim-subtle); border-radius: 99px; overflow: hidden; margin: 0.45rem 0 0.65rem; }
        #quiz-progress-bar { height: 100%; width: 0%; background: linear-gradient(90deg, var(--accent), var(--accent-2)); border-radius: 99px; transition: width 0.4s var(--spring); }
        #quiz-palette { display: flex; gap: 6px; overflow-x: auto; padding-bottom: 2px; }
        .quiz-pal-btn {
            min-width: 34px;
            height: 30px;
            padding: 0 9px;
            border-radius: var(--radius-pill);
            font-size: 0.76rem;
            font-family: var(--font-mono);
            background: var(--glass-elevated);
            border: 1px solid var(--rim-subtle);
            color: var(--text-muted);
            flex-shrink: 0;
        }
        .quiz-pal-btn.active { border-color: var(--accent); color: var(--text-main); box-shadow: 0 0 0 2.5px var(--accent-soft); }
        .quiz-pal-btn.correct { background: var(--success-bg); border-color: var(--success); color: var(--success); }
        .quiz-pal-btn.wrong { background: var(--danger-bg); border-color: var(--danger); color: var(--danger); }

        #review-filter-bar {
            display: flex;
            align-items: center;
            gap: 0.48rem;
            padding: 0.58rem 1.15rem;
            border-bottom: 1px solid var(--rim-subtle);
            overflow-x: auto;
            flex-shrink: 0;
        }
        .filter-pill {
            padding: 0.3rem 0.9rem;
            border-radius: var(--radius-pill);
            font-size: 0.76rem;
            font-weight: 700;
            background: var(--glass-elevated);
            border: 1px solid var(--rim-subtle);
            color: var(--text-muted);
            white-space: nowrap;
        }
        .filter-pill.active { background: var(--accent); border-color: transparent; color: #fff; }

        /* Question Scroll Area */
        .q-scroll { flex: 1; overflow-y: auto; padding: 1.35rem 1.5rem 2rem; }
        .q-card-inner { max-width: 860px; margin: 0 auto; }

        .q-box {
            border-radius: var(--radius-md);
            padding: 1.35rem 1.5rem;
            margin-bottom: 1.25rem;
            animation: popIn 0.28s var(--spring);
        }
        .q-box-head {
            display: flex;
            align-items: center;
            justify-content: space-between;
            flex-wrap: wrap;
            gap: 0.6rem;
            margin-bottom: 0.95rem;
            padding-bottom: 0.75rem;
            border-bottom: 1px solid var(--rim-subtle);
        }
        .q-badge {
            background: var(--accent-soft);
            color: var(--accent);
            border: 1px solid rgba(79, 70, 229, 0.22);
            padding: 0.26rem 0.8rem;
            border-radius: var(--radius-pill);
            font-weight: 700;
            font-size: 0.78rem;
            font-family: var(--font-mono);
        }
        .mark-pill { font-size: 0.75rem; font-weight: 700; padding: 0.22rem 0.58rem; border-radius: var(--radius-pill); font-family: var(--font-mono); }
        .mark-pos { background: var(--success-bg); color: var(--success); }
        .mark-neg { background: var(--danger-bg); color: var(--danger); }
        #q-time-display { font-size: 0.78rem; font-family: var(--font-mono); color: var(--text-muted); font-weight: 600; }

        .q-text { font-size: calc(1.06rem * var(--q-scale)); line-height: 1.72; color: var(--text-main); word-wrap: break-word; }
        .q-text .hindi { display: block; margin-top: 0.45rem; color: var(--text-muted); font-weight: 500; }
        .q-text img, .opt-content img, .solution-box img { max-width: 100%; height: auto; border-radius: 12px; cursor: zoom-in; margin-top: 0.5rem; }

        .options-grid { display: flex; flex-direction: column; gap: 0.75rem; }
        .opt-row {
            display: flex;
            align-items: center;
            gap: 0.9rem;
            padding: 0.95rem 1.15rem;
            background: var(--glass-elevated);
            backdrop-filter: blur(16px);
            -webkit-backdrop-filter: blur(16px);
            border: 1.5px solid var(--rim-border);
            border-radius: var(--radius-md);
            cursor: pointer;
            position: relative;
            font-size: calc(0.97rem * var(--q-scale));
            line-height: 1.5;
            box-shadow: var(--inner-shine), 0 4px 14px rgba(15, 23, 42, 0.04);
            transition: transform 0.22s var(--spring), border-color 0.2s ease, background 0.2s ease, box-shadow 0.2s ease;
        }
        .opt-row.disabled { cursor: default; }
        .opt-row:hover:not(.disabled) {
            border-color: var(--accent);
            background: var(--glass-hover);
            transform: translateX(4px);
        }
        .opt-row:active:not(.disabled) { transform: scale(0.99); }
        .opt-row.selected { border-color: var(--accent); background: var(--accent-soft); box-shadow: 0 6px 20px var(--accent-soft); }
        .opt-row.is-correct { border-color: var(--success) !important; background: var(--success-bg) !important; }
        .opt-row.is-wrong { border-color: var(--danger) !important; background: var(--danger-bg) !important; }

        .opt-key {
            width: 34px;
            height: 34px;
            border-radius: 11px;
            background: var(--glass-solid);
            border: 1px solid var(--rim-subtle);
            display: flex;
            align-items: center;
            justify-content: center;
            font-weight: 800;
            font-size: 0.84rem;
            font-family: var(--font-mono);
            flex-shrink: 0;
            transition: all 0.2s var(--spring);
        }
        .opt-row.selected .opt-key { background: var(--accent); color: #fff; border-color: transparent; }
        .opt-row.is-correct .opt-key { background: var(--success); color: #fff; border-color: transparent; }
        .opt-row.is-wrong .opt-key { background: var(--danger); color: #fff; border-color: transparent; }

        .opt-content { flex: 1; min-width: 0; word-wrap: break-word; }
        .opt-badge {
            font-size: 0.69rem;
            font-weight: 700;
            padding: 2px 9px;
            border-radius: var(--radius-pill);
            position: absolute;
            top: -10px;
            right: 14px;
            background: var(--glass-solid);
            box-shadow: 0 4px 10px rgba(0, 0, 0, 0.08);
        }
        .opt-badge.correct { color: var(--success); border: 1px solid var(--success); }
        .opt-badge.wrong { color: var(--danger); border: 1px solid var(--danger); }
        .badge-original { display: inline-block; background: var(--warning-bg); color: var(--warning); font-size: 0.7rem; font-weight: 700; padding: 2px 8px; border-radius: var(--radius-pill); margin-top: 4px; }

        .solution-box {
            margin-top: 1.25rem;
            padding: 1.25rem 1.4rem;
            border-radius: var(--radius-md);
            border-left: 4px solid var(--success);
            font-size: calc(0.95rem * var(--q-scale));
            line-height: 1.68;
            animation: popIn 0.28s var(--spring);
        }
        .sol-head { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 0.5rem; margin-bottom: 0.7rem; }

        .bottom-bar {
            padding: 0.78rem 1.15rem;
            border-top: 1px solid var(--rim-subtle);
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 0.55rem;
            flex-wrap: wrap;
            flex-shrink: 0;
        }
        .bottom-bar-group { display: flex; align-items: center; gap: 0.45rem; flex-wrap: wrap; }

        /* ============ RIGHT SIDEBAR PALETTE ============ */
        .sidebar {
            width: 316px;
            border-radius: var(--radius-lg);
            display: flex;
            flex-direction: column;
            flex-shrink: 0;
            overflow: hidden;
        }
        .user-card {
            padding: 0.95rem 1.05rem;
            border-bottom: 1px solid var(--rim-subtle);
            display: flex;
            align-items: center;
            justify-content: space-between;
        }
        .avatar {
            width: 38px;
            height: 38px;
            border-radius: 50%;
            background: linear-gradient(135deg, var(--accent), var(--accent-2));
            color: #fff;
            display: flex;
            align-items: center;
            justify-content: center;
            font-weight: 800;
            font-size: 0.95rem;
            box-shadow: 0 6px 14px var(--accent-soft);
        }

        .legend-area {
            padding: 0.85rem 1rem;
            border-bottom: 1px solid var(--rim-subtle);
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 0.55rem;
            font-size: 0.74rem;
            color: var(--text-muted);
            font-weight: 600;
        }
        .shape {
            width: 28px;
            height: 28px;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            font-weight: 700;
            font-size: 0.74rem;
            font-family: var(--font-mono);
            border-radius: 9px;
            flex-shrink: 0;
        }
        .s-ans { background: var(--success); color: #fff; border-color: transparent; }
        .s-notans { background: var(--danger); color: #fff; border-color: transparent; }
        .s-notvis { background: var(--glass-solid); color: var(--text-muted); border: 1px solid var(--rim-subtle); }
        .s-mark { background: var(--purple); color: #fff; border-radius: 50%; border-color: transparent; }
        .s-ansmark { background: var(--purple); color: #fff; border-radius: 50%; position: relative; border-color: transparent; }
        .s-ansmark::after {
            content: '';
            position: absolute;
            bottom: -1px;
            right: -1px;
            width: 9px;
            height: 9px;
            background: var(--success);
            border-radius: 50%;
            border: 2px solid var(--glass-solid);
        }
        .s-correct-review { background: var(--success) !important; color: #fff !important; border-color: transparent !important; }
        .s-wrong-review { background: var(--danger) !important; color: #fff !important; border-color: transparent !important; }
        .s-unatt-review { background: var(--glass-solid) !important; color: var(--text-muted) !important; border: 1px solid var(--rim-subtle) !important; }

        .pal-grid { padding: 1rem; display: grid; grid-template-columns: repeat(5, 1fr); gap: 0.6rem; overflow-y: auto; flex: 1; align-content: start; }
        .pal-btn { width: 100%; height: 40px; padding: 0; margin: 0 auto; border-radius: 12px; }
        .pal-btn.active-q { box-shadow: 0 0 0 2.5px var(--accent), 0 0 14px var(--accent-soft); }
        .pal-btn.filtered-out { opacity: 0.22; }

        .sidebar-foot { padding: 0.95rem 1rem; border-top: 1px solid var(--rim-subtle); }

        .mobile-overlay { display: none; position: fixed; inset: 0; background: rgba(15, 23, 42, 0.36); backdrop-filter: blur(6px); z-index: 40; }
        .mobile-overlay.show-mobile { display: block; }
        #mobile-pal-btn, #mobile-close-btn { display: none; }

        /* ============ MODALS & LIGHTBOX ============ */
        .modal-wrap {
            position: fixed;
            inset: 0;
            background: rgba(15, 23, 42, 0.42);
            backdrop-filter: blur(10px);
            -webkit-backdrop-filter: blur(10px);
            display: flex;
            align-items: center;
            justify-content: center;
            z-index: 100;
            padding: 1rem;
        }
        .modal-box {
            width: 100%;
            max-width: 680px;
            background: var(--glass-solid);
            backdrop-filter: blur(28px) saturate(180%);
            -webkit-backdrop-filter: blur(28px) saturate(180%);
            border: 1px solid var(--rim-border);
            border-radius: var(--radius-lg);
            box-shadow: var(--shadow), var(--inner-shine);
            overflow: hidden;
            max-height: 90vh;
            display: flex;
            flex-direction: column;
            animation: popIn 0.28s var(--spring);
        }
        .modal-head { padding: 1.1rem 1.4rem; border-bottom: 1px solid var(--rim-subtle); display: flex; justify-content: space-between; align-items: center; font-weight: 800; font-size: 1.05rem; }
        .modal-body { padding: 1.4rem; overflow-y: auto; }
        .modal-foot { padding: 1rem 1.4rem; border-top: 1px solid var(--rim-subtle); display: flex; justify-content: flex-end; gap: 0.55rem; flex-wrap: wrap; }

        .sum-table { width: 100%; border-collapse: collapse; text-align: center; font-size: 0.9rem; }
        .sum-table th, .sum-table td { padding: 0.9rem; border-bottom: 1px solid var(--rim-subtle); }
        .sum-table th { color: var(--text-muted); font-size: 0.74rem; text-transform: uppercase; letter-spacing: 0.06em; }
        .sum-table td { font-family: var(--font-mono); font-weight: 800; font-size: 1.2rem; }

        .analysis-top { display: flex; align-items: center; gap: 1.5rem; margin-bottom: 1.25rem; flex-wrap: wrap; justify-content: center; }
        .donut-chart {
            width: 142px;
            height: 142px;
            border-radius: 50%;
            display: flex;
            align-items: center;
            justify-content: center;
            background: conic-gradient(var(--success) 0deg, var(--danger) 0deg, var(--rim-subtle) 0deg);
            flex-shrink: 0;
            box-shadow: 0 10px 26px rgba(15, 23, 42, 0.10);
        }
        .donut-inner {
            width: 106px;
            height: 106px;
            border-radius: 50%;
            background: var(--glass-solid);
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
        }
        .donut-inner .acc-val { font-size: 1.45rem; font-weight: 800; font-family: var(--font-mono); }
        .donut-inner .acc-lbl { font-size: 0.66rem; color: var(--text-muted); text-transform: uppercase; font-weight: 700; letter-spacing: 0.06em; }

        .analysis-grid { flex: 1; min-width: 220px; display: grid; grid-template-columns: repeat(2, 1fr); gap: 0.75rem; }
        .a-card { border-radius: var(--radius-md); padding: 0.95rem; text-align: center; }
        .a-card h2 { font-size: 1.55rem; font-family: var(--font-mono); margin-bottom: 0.15rem; }
        .a-card p { font-size: 0.72rem; color: var(--text-muted); font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em; }

        #lightbox {
            position: fixed;
            inset: 0;
            background: rgba(0, 0, 0, 0.85);
            backdrop-filter: blur(8px);
            z-index: 250;
            display: flex;
            align-items: center;
            justify-content: center;
            padding: 1.5rem;
            cursor: zoom-out;
        }
        #lightbox img { max-width: 96vw; max-height: 92vh; border-radius: 14px; background: #fff; padding: 8px; }

        /* ============ RESPONSIVE ============ */
        @media (max-width: 860px) {
            .inst-grid { grid-template-columns: 1fr; }
            .bento-stats { grid-template-columns: repeat(2, 1fr); }
            #test-title { max-width: 40vw; font-size: 0.86rem; }
        }
        @media (max-width: 768px) {
            #app-container { height: 100vh; height: 100dvh; padding: 0.45rem; gap: 0.45rem; }
            .app-header {
                height: auto;
                min-height: 52px;
                border-radius: 18px;
                padding: 0.5rem 0.7rem;
                flex-wrap: wrap;
                gap: 0.45rem;
            }
            .hdr-left { flex: 1 1 0; min-width: 0; gap: 0.5rem; }
            #test-title { max-width: none; width: 100%; font-size: 0.85rem; }
            .timer-pill { order: 3; width: 100%; justify-content: center; padding: 0.28rem 0.8rem; font-size: 0.84rem; }
            .hdr-controls { order: 2; gap: 0.3rem; }
            .q-pane { border-radius: 18px; }
            .section-bar { padding: 0.55rem 0.85rem; }
            .sidebar {
                position: fixed;
                top: 0.45rem;
                bottom: 0.45rem;
                right: -105%;
                width: 85%;
                max-width: 320px;
                z-index: 70;
                transition: right 0.32s var(--spring);
                background: var(--glass-solid);
                backdrop-filter: none;
                -webkit-backdrop-filter: none;
            }
            .sidebar.show-mobile { right: 0.45rem; }
            #mobile-pal-btn, #mobile-close-btn { display: inline-flex; flex-shrink: 0; }
            .q-scroll { padding: 0.9rem 0.75rem 1.25rem; }
            .q-box { padding: 0.95rem 0.9rem; }
            .bottom-bar { padding: 0.6rem 0.7rem; gap: 0.45rem; }
            .bottom-bar button { font-size: 0.78rem; padding: 0.5rem 0.75rem; }
            #test-actions .bottom-bar-group { flex: 1 1 100%; display: grid; grid-template-columns: repeat(3, 1fr); gap: 0.4rem; }
            #test-actions > .btn-primary { width: 100%; }
            .hide-sm { display: none !important; }
        }
    </style>
</head>

<body>
    <!-- Ambient Drifting Gradient Orbs -->
    <div class="ambient-canvas">
        <div class="orb orb-1"></div>
        <div class="orb orb-2"></div>
        <div class="orb orb-3"></div>
        <div class="orb orb-4"></div>
    </div>

    <div id="toast-container"></div>

    <!-- ================= START / INSTRUCTION SCREEN ================= -->
    <div id="instruction-screen">
        <div class="inst-card liquid-glass">
            <div class="inst-header">
                <div class="flex items-center gap-3">
                    <div class="brand-orb">L</div>
                    <div>
                        <div class="inst-title">__SAFE_TITLE__</div>
                        <div class="inst-sub">Competitive Exam CBT &amp; Interactive Practice Portal</div>
                    </div>
                </div>
                <div class="flex items-center gap-2">
                    <span class="engine-badge">✦ LEO MEDIA DOWNLOADER</span>
                    <button class="icon-btn" onclick="cycleTheme()" id="inst-theme-btn">☀️ Light Glass</button>
                </div>
            </div>

            <div class="inst-body">
                <div class="bento-stats" id="dynamic-exam-info"></div>

                <div class="inst-grid">
                    <div class="panel-box glass-tile">
                        <h3>Exam Guidelines</h3>
                        <ol>
                            <li><strong>Test Mode</strong> simulates a real CBT exam with a live countdown timer and final submission.</li>
                            <li><strong>Quiz Mode</strong> reveals instant green/red feedback and live step-by-step solutions.</li>
                            <li>Your progress is auto-saved in <code>localStorage</code> so refreshing never loses your answers.</li>
                            <li>Switch between <strong>Light Glass</strong> and <strong>Paper Glass</strong> themes anytime.</li>
                        </ol>
                        <div class="legend-mini-list">
                            <div class="legend-mini-item"><div class="shape s-notvis">1</div> Not Visited</div>
                            <div class="legend-mini-item"><div class="shape s-notans">2</div> Not Answered</div>
                            <div class="legend-mini-item"><div class="shape s-ans">3</div> Answered</div>
                            <div class="legend-mini-item"><div class="shape s-mark">4</div> Marked Review</div>
                            <div class="legend-mini-item" style="grid-column:span 2;"><div class="shape s-ansmark">5</div> Answered &amp; Marked (Counted for evaluation)</div>
                        </div>
                    </div>

                    <div class="panel-box glass-tile flex-col justify-between gap-4">
                        <div>
                            <h3>Candidate Setup</h3>
                            <label for="student-name" style="display:block; font-size:0.78rem; font-weight:700; margin-bottom:0.42rem; color:var(--text-muted);">Student Name</label>
                            <input type="text" id="student-name" class="input-field" value="" placeholder="Enter your full name" autocomplete="off">

                            <label style="display:block; font-size:0.78rem; font-weight:700; margin-top:1.05rem; color:var(--text-muted);">Select Mode</label>
                            <div class="mode-cards">
                                <label class="mode-card active" id="mode-card-test">
                                    <input type="radio" name="exam-mode" value="test" checked onchange="syncModeCards()">
                                    <strong>🎯 Test Mode</strong>
                                    <span>CBT timer &amp; final analysis</span>
                                </label>
                                <label class="mode-card" id="mode-card-quiz">
                                    <input type="radio" name="exam-mode" value="quiz" onchange="syncModeCards()">
                                    <strong>⚡ Quiz Mode</strong>
                                    <span>Instant check &amp; solution</span>
                                </label>
                            </div>
                        </div>
                    </div>
                </div>

                <div class="tg-cta">
                    <p>📢 <strong>Join our Official Telegram Channel</strong> for daily free tests for <strong>SSC, Defence, Banking, Railway</strong> &amp; other competitive exams! 🚀</p>
                    <a href="https://t.me/durov" target="_blank" class="tg-btn">
                        <svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor">
                            <path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm4.64 6.8c-.15 1.58-.8 5.42-1.13 7.19-.14.75-.42 1-.68 1.03-.58.05-1.02-.38-1.58-.75-.88-.58-1.38-.94-2.23-1.5-.99-.65-.35-1.01.22-1.59.15-.15 2.71-2.48 2.76-2.69.01-.03.01-.14-.07-.19-.08-.05-.19-.02-.27 0-.12.03-1.98 1.25-5.58 3.68-.53.36-1.01.54-1.44.53-.47-.01-1.38-.27-2.06-.49-.83-.27-1.49-.41-1.43-.87.03-.23.36-.48.97-.75 3.79-1.65 6.32-2.73 7.58-3.26 3.61-1.5 4.36-1.77 4.85-1.78.11 0 .35.03.49.14.12.09.15.22.16.33.01.07.01.16 0 .28z"/>
                        </svg>
                        Join Telegram
                    </a>
                </div>
            </div>

            <div class="inst-footer">
                <label class="agree-label">
                    <input type="checkbox" id="agree-check">
                    I have read and understood the instructions.
                </label>
                <button class="btn-primary" onclick="startTest()" style="padding:0.78rem 2.1rem; font-size:0.95rem;">
                    I am ready to begin →
                </button>
            </div>
        </div>
    </div>

    <div class="mobile-overlay" id="mobile-overlay" onclick="toggleMobilePalette()"></div>

    <!-- ================= WORKSPACE ================= -->
    <div id="app-container" class="hidden">
        <header class="app-header liquid-glass">
            <div class="hdr-left">
                <button id="mobile-pal-btn" class="icon-btn" onclick="toggleMobilePalette()">☰</button>
                <span id="test-title">__SAFE_TITLE__</span>
            </div>

            <div class="timer-pill" id="timer-ui">
                <span>⏱</span>
                <span id="timer-text">00:00:00</span>
            </div>

            <div class="hdr-controls">
                <button class="icon-btn hide-sm" onclick="changeFont(-0.08)" title="Decrease Font">A-</button>
                <button class="icon-btn hide-sm" onclick="changeFont(0.08)" title="Increase Font">A+</button>
                <button class="icon-btn" onclick="cycleTheme()" id="hdr-theme-btn" title="Switch Theme">☀️</button>
                <button class="icon-btn hide-sm" onclick="toggleFullscreen()" title="Fullscreen">⛶</button>
                <button class="btn-primary hidden" id="hdr-analysis-btn" onclick="openAnalysisModal()" style="padding:0.42rem 0.9rem; font-size:0.8rem;">Analysis</button>
            </div>
        </header>

        <div class="main-body">
            <div class="q-pane liquid-glass">
                <div class="section-bar">
                    <div id="section-tabs"></div>
                    <span class="engine-badge hide-sm">✦ LEO MEDIA DOWNLOADER</span>
                </div>

                <div id="quiz-header" class="hidden">
                    <div class="flex justify-between items-center" style="font-size:0.8rem; color:var(--text-muted); font-weight:600;">
                        <span>Quiz Progress</span>
                        <span id="quiz-progress-text" style="font-family:var(--font-mono);">1 of 1</span>
                    </div>
                    <div class="quiz-progress-track"><div id="quiz-progress-bar"></div></div>
                    <div id="quiz-palette"></div>
                </div>

                <div id="review-filter-bar" class="hidden">
                    <span style="font-size:0.72rem; font-weight:800; color:var(--text-muted); text-transform:uppercase; letter-spacing:0.06em;">Filter:</span>
                    <button class="filter-pill active" data-filter="all" onclick="setReviewFilter('all')">All</button>
                    <button class="filter-pill" data-filter="correct" onclick="setReviewFilter('correct')">Correct</button>
                    <button class="filter-pill" data-filter="wrong" onclick="setReviewFilter('wrong')">Wrong</button>
                    <button class="filter-pill" data-filter="skipped" onclick="setReviewFilter('skipped')">Skipped</button>
                </div>

                <div class="q-scroll">
                    <div class="q-card-inner">
                        <div class="q-box glass-tile">
                            <div class="q-box-head">
                                <div class="flex items-center gap-2">
                                    <span class="q-badge" id="q-no">No. 1 / 1</span>
                                    <span id="q-time-display">⏱ 00:00</span>
                                </div>
                                <div class="flex items-center gap-2">
                                    <span class="mark-pill mark-pos" id="display-pos-mark">+1</span>
                                    <span class="mark-pill mark-neg" id="display-neg-mark">-0</span>
                                </div>
                            </div>
                            <div class="q-text" id="q-text"></div>
                        </div>

                        <div class="options-grid" id="opt-container"></div>

                        <div class="flex items-center gap-2" style="margin-top:1.25rem;">
                            <button id="btn-solution" class="btn-primary hidden" onclick="toggleSolution()">View Solution</button>
                        </div>
                        <div id="sol-box" class="solution-box glass-tile hidden"></div>
                    </div>
                </div>

                <!-- Test Mode Controls -->
                <div class="bottom-bar" id="test-actions">
                    <div class="bottom-bar-group">
                        <button onclick="prevQ()">← Prev</button>
                        <button class="btn-outline-danger" onclick="clearAns()">Clear</button>
                        <button class="btn-outline-accent" onclick="markAns()">Mark &amp; Save</button>
                    </div>
                    <button class="btn-primary" onclick="nextQ()">Save &amp; Next →</button>
                </div>

                <!-- Quiz Mode Controls -->
                <div class="bottom-bar hidden" id="quiz-actions">
                    <div class="bottom-bar-group">
                        <button onclick="prevQ()">← Previous</button>
                        <button class="btn-outline-accent" onclick="openSubmitModal()" id="btn-q-submit">Submit Quiz</button>
                    </div>
                    <button class="btn-primary" onclick="nextQ()" id="btn-q-next">Skip →</button>
                </div>

                <!-- Review Mode Controls -->
                <div class="bottom-bar hidden" id="review-nav-bar">
                    <button onclick="prevQ()">← Previous</button>
                    <label class="flex items-center gap-2" style="font-size:0.84rem; font-weight:600; cursor:pointer;">
                        <input type="checkbox" id="reattempt-toggle" onchange="toggleReattempt()" style="accent-color:var(--accent); width:16px; height:16px;">
                        Re-attempt Mode
                    </label>
                    <button class="btn-primary" onclick="nextQ()">Next →</button>
                </div>
            </div>

            <!-- Right Frosted Question Palette -->
            <aside class="sidebar liquid-glass">
                <div class="user-card">
                    <div class="flex items-center gap-2">
                        <div class="avatar" id="u-avatar">U</div>
                        <div>
                            <div style="font-weight:700; font-size:0.9rem;" id="u-name">Student</div>
                            <div style="font-size:0.72rem; color:var(--text-muted);" id="u-mode-lbl">Test Mode</div>
                        </div>
                    </div>
                    <button class="icon-btn" id="mobile-close-btn" onclick="toggleMobilePalette()">✕</button>
                </div>

                <div class="legend-area" id="test-legend">
                    <div class="flex items-center gap-2"><div class="shape s-ans" id="c-ans">0</div> Answered</div>
                    <div class="flex items-center gap-2"><div class="shape s-notans" id="c-notans">0</div> Not Ans</div>
                    <div class="flex items-center gap-2"><div class="shape s-notvis" id="c-notvis">0</div> Not Visited</div>
                    <div class="flex items-center gap-2"><div class="shape s-mark" id="c-mark">0</div> Marked</div>
                    <div class="flex items-center gap-2" style="grid-column:span 2;"><div class="shape s-ansmark" id="c-ansmark">0</div> Answered &amp; Marked</div>
                </div>

                <div class="pal-grid" id="palette"></div>

                <div class="sidebar-foot" id="sidebar-foot">
                    <button class="btn-success" style="width:100%; padding:0.8rem; font-size:0.92rem;" onclick="openSubmitModal()">Submit Test</button>
                </div>
            </aside>
        </div>
    </div>

    <!-- ================= SUBMIT CONFIRMATION MODAL ================= -->
    <div id="submit-modal" class="modal-wrap hidden">
        <div class="modal-box" style="max-width:520px;">
            <div class="modal-head">
                <span>Submit Confirmation</span>
                <button class="icon-btn" onclick="closeSubmitModal()">✕</button>
            </div>
            <div class="modal-body">
                <p style="font-size:0.88rem; color:var(--text-muted); margin-bottom:1rem;">Review your attempt summary before final submission:</p>
                <table class="sum-table">
                    <tr><th>Total</th><th>Answered</th><th>Marked</th><th>Unattempted</th></tr>
                    <tr>
                        <td id="m-tot">0</td>
                        <td id="m-ans" style="color:var(--success);">0</td>
                        <td id="m-mark" style="color:var(--purple);">0</td>
                        <td id="m-notans" style="color:var(--danger);">0</td>
                    </tr>
                </table>
            </div>
            <div class="modal-foot">
                <button onclick="closeSubmitModal()">Cancel</button>
                <button class="btn-success" onclick="submitExam()">Confirm Submit</button>
            </div>
        </div>
    </div>

    <!-- ================= ANALYSIS MODAL ================= -->
    <div id="analysis-modal" class="modal-wrap hidden">
        <div class="modal-box">
            <div class="modal-head">
                <span>Performance Analysis</span>
                <button class="icon-btn" onclick="closeAnalysisModal()">✕</button>
            </div>
            <div class="modal-body">
                <div class="analysis-top">
                    <div class="donut-chart" id="donut-chart">
                        <div class="donut-inner">
                            <span class="acc-val" id="a-acc">0%</span>
                            <span class="acc-lbl">Accuracy</span>
                        </div>
                    </div>
                    <div class="analysis-grid">
                        <div class="a-card glass-tile"><h2 style="color:var(--accent);" id="a-score">0</h2><p>Score</p></div>
                        <div class="a-card glass-tile"><h2 style="color:var(--accent-2);" id="a-time">00:00</h2><p>Time Taken</p></div>
                        <div class="a-card glass-tile"><h2 style="color:var(--success);" id="a-corr">0</h2><p>Correct</p></div>
                        <div class="a-card glass-tile"><h2 style="color:var(--danger);" id="a-wrong">0</h2><p>Wrong</p></div>
                    </div>
                </div>
                <div style="text-align:center; font-size:0.86rem; color:var(--text-muted);">
                    Attempted: <strong id="a-attempted" style="color:var(--text-main);">0</strong> &nbsp;|&nbsp;
                    Unattempted: <strong id="a-unatt" style="color:var(--text-main);">0</strong> &nbsp;|&nbsp;
                    Total Questions: <strong id="a-total" style="color:var(--text-main);">0</strong>
                </div>
            </div>
            <div class="modal-foot">
                <button class="btn-primary" onclick="closeAnalysisModal()">Review Solutions</button>
                <button onclick="shareOnTelegram()" style="border-color:#229ed9; color:#229ed9;">Share on Telegram</button>
                <button onclick="downloadResponseCard()">Download Card (.html)</button>
                <button class="btn-warning" onclick="reattemptFullTest()">Full Re-attempt</button>
            </div>
        </div>
    </div>

    <!-- ================= IMAGE LIGHTBOX ================= -->
    <div id="lightbox" class="hidden" onclick="this.classList.add('hidden')">
        <img id="lightbox-img" src="" alt="Zoomed diagram">
    </div>

    <script>
        const DEFAULT_TEST_TIME = __TOTAL_SECONDS__;
        const testData = __TEST_DATA_JSON__;

        const themes = ['light', 'paper'];
        const themeLabels = { light: '☀️ Light Glass', paper: '📜 Paper Glass' };
        let currentTheme = localStorage.getItem('guts_liquid_theme') || 'light';
        let qScale = parseFloat(localStorage.getItem('guts_liquid_scale') || '1');
        const storageKey = 'guts_liquid_state_' + (document.title.replace(/[^a-zA-Z0-9]/g, '_') || 'default');

        let s = {
            qs: testData,
            idx: 0,
            res: {},
            time: DEFAULT_TEST_TIME,
            timer: null,
            mode: 'test',
            showSol: false,
            isReattempt: false,
            name: '',
            examMode: 'test',
            reviewFilter: 'all'
        };
        let lastQTime = null;
        let sectionStarts = {};
        let sectionOrder = [];

        function getPosMark(q) {
            if (!q) return 1;
            const v = (q.positive_marks !== undefined && q.positive_marks !== '') ? q.positive_marks : q.correct_score;
            const n = parseFloat(v);
            return Number.isFinite(n) ? n : 1;
        }
        function getNegMark(q) {
            if (!q) return 0;
            const v = (q.negative_marks !== undefined && q.negative_marks !== '') ? q.negative_marks : q.negative_score;
            const n = parseFloat(v);
            return Number.isFinite(n) ? n : 0;
        }

        function showToast(msg) {
            const c = document.getElementById('toast-container');
            const t = document.createElement('div');
            t.className = 'toast';
            t.innerText = msg;
            c.appendChild(t);
            setTimeout(() => t.remove(), 2600);
        }

        function applyTheme(t) {
            currentTheme = themes.includes(t) ? t : 'light';
            document.documentElement.setAttribute('data-theme', currentTheme);
            localStorage.setItem('guts_liquid_theme', currentTheme);
            const lbl = themeLabels[currentTheme];
            const b1 = document.getElementById('inst-theme-btn');
            const b2 = document.getElementById('hdr-theme-btn');
            if (b1) b1.innerText = lbl;
            if (b2) b2.innerText = lbl.split(' ')[0];
        }
        function cycleTheme() { applyTheme(themes[(themes.indexOf(currentTheme) + 1) % themes.length]); }
        function changeFont(delta) {
            qScale = Math.max(0.82, Math.min(1.42, +(qScale + delta).toFixed(2)));
            document.documentElement.style.setProperty('--q-scale', qScale);
            localStorage.setItem('guts_liquid_scale', qScale);
        }
        function syncModeCards() {
            const val = document.querySelector('input[name="exam-mode"]:checked').value;
            document.getElementById('mode-card-test').classList.toggle('active', val === 'test');
            document.getElementById('mode-card-quiz').classList.toggle('active', val === 'quiz');
        }

        function saveState() {
            if (s.mode === 'review') return;
            try {
                localStorage.setItem(storageKey, JSON.stringify({
                    res: s.res, time: s.time, idx: s.idx, name: s.name, mode: s.mode, examMode: s.examMode
                }));
            } catch (e) {}
        }

        function loadState() {
            try {
                const raw = localStorage.getItem(storageKey);
                if (!raw) return false;
                const p = JSON.parse(raw);
                s.res = p.res || {};
                s.time = typeof p.time === 'number' ? p.time : DEFAULT_TEST_TIME;
                s.idx = typeof p.idx === 'number' ? p.idx : 0;
                s.name = p.name || '';
                s.mode = p.mode || 'test';
                s.examMode = p.examMode || 'test';
                return true;
            } catch (e) { return false; }
        }

        function formatHMS(sec) {
            sec = Math.max(0, Math.floor(sec));
            return `${String(Math.floor(sec / 3600)).padStart(2, '0')}:${String(Math.floor((sec % 3600) / 60)).padStart(2, '0')}:${String(sec % 60).padStart(2, '0')}`;
        }

        function populateInstructions() {
            const q0 = s.qs[0] || {};
            const durMin = Math.round(DEFAULT_TEST_TIME / 60);
            const pos = getPosMark(q0);
            const neg = getNegMark(q0);
            document.getElementById('dynamic-exam-info').innerHTML = `
                <div class="bento-stat glass-tile"><div class="val" style="color:var(--accent);">${s.qs.length}</div><div class="lbl">Questions</div></div>
                <div class="bento-stat glass-tile"><div class="val" style="color:var(--accent-2);">${durMin}m</div><div class="lbl">Duration</div></div>
                <div class="bento-stat glass-tile"><div class="val" style="color:var(--success);">+${pos}</div><div class="lbl">Correct Mark</div></div>
                <div class="bento-stat glass-tile"><div class="val" style="color:var(--danger);">-${neg}</div><div class="lbl">Negative Mark</div></div>
            `;
        }

        window.onload = () => {
            applyTheme(currentTheme);
            document.documentElement.style.setProperty('--q-scale', qScale);
            populateInstructions();

            document.addEventListener('click', (e) => {
                if (e.target.tagName === 'IMG' && (e.target.closest('.q-text') || e.target.closest('.opt-content') || e.target.closest('.solution-box'))) {
                    document.getElementById('lightbox-img').src = e.target.src;
                    document.getElementById('lightbox').classList.remove('hidden');
                }
            });

            if (loadState() && s.mode === 'test' && Object.keys(s.res).length > 0) {
                if (confirm("You have an incomplete test saved. Do you want to resume it?")) {
                    document.getElementById('student-name').value = s.name;
                    document.getElementById('agree-check').checked = true;
                    const modeRadio = document.querySelector(`input[name="exam-mode"][value="${s.examMode}"]`);
                    if (modeRadio) modeRadio.checked = true;
                    syncModeCards();
                    startTest(true);
                }
            }
        };

        document.addEventListener('contextmenu', e => e.preventDefault());
        document.addEventListener('copy', e => { e.preventDefault(); showToast("Copying is disabled."); });

        function startTest(isResume = false) {
            if (!s.qs || !s.qs.length) {
                showToast("No questions available in this quiz.");
                return;
            }
            if (!document.getElementById('agree-check').checked) {
                showToast("Please check the agreement box to begin.");
                return;
            }
            const nameVal = document.getElementById('student-name').value.trim();
            if (!nameVal) {
                showToast("Please enter your name.");
                document.getElementById('student-name').focus();
                return;
            }
            s.name = nameVal;
            s.examMode = document.querySelector('input[name="exam-mode"]:checked').value;
            document.getElementById('instruction-screen').classList.add('hidden');
            document.getElementById('app-container').classList.remove('hidden');
            initData(isResume);
        }

        function initSections() {
            sectionStarts = {};
            sectionOrder = [];
            s.qs.forEach((q, i) => {
                const sKey = String(q.section_id || q.subject || q.section_name || 'General');
                if (sectionStarts[sKey] === undefined) {
                    sectionStarts[sKey] = i;
                    sectionOrder.push(sKey);
                }
            });
            const tabsContainer = document.getElementById('section-tabs');
            tabsContainer.innerHTML = '';
            let secCounter = 1;
            sectionOrder.forEach(sKey => {
                const q = s.qs[sectionStarts[sKey]];
                const sName = q.subject || q.section_name || (sKey === 'General' ? 'General' : `Section ${secCounter++}`);
                const btn = document.createElement('button');
                btn.className = 'btn-sec-tab';
                btn.dataset.seckey = sKey;
                btn.innerText = sName;
                btn.onclick = () => loadQ(sectionStarts[sKey]);
                tabsContainer.appendChild(btn);
            });
        }

        function initData(isResume = false) {
            if (!isResume) {
                s.res = {};
                s.qs.forEach((_, i) => s.res[i] = { opt: null, stat: 'notvis', reopt: null, timeSpent: 0 });
                s.time = DEFAULT_TEST_TIME;
                s.idx = 0;
            } else {
                s.qs.forEach((_, i) => {
                    if (!s.res[i]) s.res[i] = { opt: null, stat: 'notvis', reopt: null, timeSpent: 0 };
                    else if (s.res[i].timeSpent === undefined) s.res[i].timeSpent = 0;
                });
                if (s.idx < 0 || s.idx >= s.qs.length) s.idx = 0;
            }

            document.getElementById('u-name').innerText = s.name;
            document.getElementById('u-avatar').innerText = s.name.charAt(0).toUpperCase();
            document.getElementById('u-mode-lbl').innerText = s.examMode === 'quiz' ? 'Quiz Mode' : 'Test Mode';

            initSections();
            buildPalette();
            buildQuizPalette();

            const isQuiz = s.examMode === 'quiz';
            document.getElementById('timer-ui').classList.toggle('hidden', isQuiz);
            document.getElementById('quiz-header').classList.toggle('hidden', !isQuiz);
            document.getElementById('quiz-actions').classList.toggle('hidden', !isQuiz);
            document.getElementById('test-actions').classList.toggle('hidden', isQuiz);
            document.querySelector('.sidebar').classList.toggle('hidden', isQuiz);
            document.getElementById('mobile-pal-btn').classList.toggle('hidden', isQuiz);

            startClock();
            loadQ(s.idx);
        }

        function buildPalette() {
            const grid = document.getElementById('palette');
            grid.innerHTML = '';
            s.qs.forEach((_, i) => {
                const btn = document.createElement('button');
                btn.className = 'shape pal-btn s-notvis';
                btn.innerText = i + 1;
                btn.id = `pal-${i}`;
                btn.onclick = () => { loadQ(i); if (window.innerWidth <= 768) toggleMobilePalette(); };
                grid.appendChild(btn);
            });
        }

        function buildQuizPalette() {
            const grid = document.getElementById('quiz-palette');
            grid.innerHTML = '';
            s.qs.forEach((_, i) => {
                const btn = document.createElement('button');
                btn.className = 'quiz-pal-btn';
                btn.innerText = i + 1;
                btn.id = `qpal-${i}`;
                btn.onclick = () => loadQ(i);
                grid.appendChild(btn);
            });
        }

        function toggleMobilePalette() {
            document.querySelector('.sidebar').classList.toggle('show-mobile');
            document.getElementById('mobile-overlay').classList.toggle('show-mobile');
        }

        function getQuestionStatus(i) {
            const cIdx = Math.max(0, (parseInt(s.qs[i].answer, 10) || 1) - 1);
            const opt = s.res[i].opt;
            if (opt === null) return 'skipped';
            return opt === cIdx ? 'correct' : 'wrong';
        }

        function setReviewFilter(f) {
            s.reviewFilter = f;
            document.querySelectorAll('.filter-pill').forEach(p => p.classList.toggle('active', p.dataset.filter === f));
            syncPalette();
            syncQuizPalette(s.idx);
            if (f !== 'all' && getQuestionStatus(s.idx) !== f) {
                const first = s.qs.findIndex((_, i) => getQuestionStatus(i) === f);
                if (first !== -1) loadQ(first);
                else showToast(`No ${f} questions found.`);
            }
        }

        function loadQ(index) {
            if (index < 0 || index >= s.qs.length) return;
            if (lastQTime !== null && s.mode === 'test') {
                const spent = Math.floor((Date.now() - lastQTime) / 1000);
                if (s.res[s.idx] && !(s.examMode === 'quiz' && s.res[s.idx].opt !== null)) {
                    s.res[s.idx].timeSpent += spent;
                }
            }
            if (s.mode === 'review' && s.isReattempt && s.idx !== index) s.showSol = false;
            s.idx = index;
            lastQTime = Date.now();
            if (s.mode === 'test') {
                if (s.res[index].stat === 'notvis') s.res[index].stat = 'notans';
                saveState();
            }

            const q = s.qs[index];
            const activeSecKey = String(q.section_id || q.subject || q.section_name || 'General');
            document.querySelectorAll('.btn-sec-tab').forEach(btn => btn.classList.toggle('active', btn.dataset.seckey === activeSecKey));

            document.getElementById('q-no').innerText = `No. ${index + 1} / ${s.qs.length}`;
            document.getElementById('display-pos-mark').innerText = '+' + getPosMark(q);
            document.getElementById('display-neg-mark').innerText = '-' + getNegMark(q);
            const qt = s.res[index].timeSpent || 0;
            document.getElementById('q-time-display').innerText = `⏱ ${String(Math.floor(qt / 60)).padStart(2, '0')}:${String(qt % 60).padStart(2, '0')}`;
            document.getElementById('q-text').innerHTML = q.question || '';

            const optsCon = document.getElementById('opt-container');
            optsCon.innerHTML = '';
            const cIdx = Math.max(0, (parseInt(q.answer, 10) || 1) - 1);
            const isQuizAnswered = (s.mode === 'test' && s.examMode === 'quiz' && s.res[index].opt !== null);

            let optionsCount = 0;
            for (let i = 1; i <= 10; i++) {
                if (q[`option_${i}`] || q[`option_image_${i}`]) optionsCount++;
            }
            if (optionsCount === 0) optionsCount = 4;

            for (let i = 1; i <= optionsCount; i++) {
                const txt = q[`option_${i}`] || '';
                const img = q[`option_image_${i}`] ? `<div><img src="${q[`option_image_${i}`]}"></div>` : '';
                if (!txt && !img) continue;

                const oIdx = i - 1;
                const isOrigOpt = s.res[index].opt === oIdx;
                const isReopt = s.res[index].reopt === oIdx;
                const div = document.createElement('div');
                div.className = 'opt-row';

                if (s.mode === 'test' && s.examMode !== 'quiz') {
                    if (isOrigOpt) div.classList.add('selected');
                    div.onclick = () => selOpt(oIdx);
                } else if (s.mode === 'test' && s.examMode === 'quiz') {
                    if (isQuizAnswered) {
                        div.classList.add('disabled');
                        if (oIdx === cIdx) div.classList.add('is-correct');
                        else if (isOrigOpt) div.classList.add('is-wrong');
                    } else {
                        div.onclick = () => selOptQuiz(oIdx);
                    }
                } else {
                    if (s.isReattempt) {
                        div.onclick = () => { s.res[s.idx].reopt = oIdx; s.showSol = true; loadQ(s.idx); };
                        if (isReopt || (s.showSol && oIdx === cIdx)) {
                            if (oIdx === cIdx) div.classList.add('is-correct');
                            else if (isReopt) div.classList.add('is-wrong');
                        }
                    } else {
                        div.classList.add('disabled');
                        if (oIdx === cIdx) div.classList.add('is-correct');
                        else if (isOrigOpt) div.classList.add('is-wrong');
                    }
                }

                div.innerHTML = `<div class="opt-key">${String.fromCharCode(65 + oIdx)}</div><div class="opt-content">${txt}${img}${s.mode === 'review' && s.isReattempt && isOrigOpt ? '<br><span class="badge-original">Your Original Answer</span>' : ''}</div>`;

                if (isQuizAnswered || (s.mode === 'review' && !s.isReattempt)) {
                    if (oIdx === cIdx) div.innerHTML += '<span class="opt-badge correct">Correct ✓</span>';
                    else if (isOrigOpt) div.innerHTML += '<span class="opt-badge wrong">Your Answer ✕</span>';
                }
                optsCon.appendChild(div);
            }

            const solBox = document.getElementById('sol-box');
            const solBtn = document.getElementById('btn-solution');
            if (s.mode === 'review' || isQuizAnswered) {
                let solHtml = q.solution_text || '';
                if (q.solution_image_1) solHtml += `<br><img src="${q.solution_image_1}">`;
                if (q.solution_image_2) solHtml += `<br><img src="${q.solution_image_2}">`;
                const tmp = document.createElement('div');
                tmp.innerHTML = solHtml;
                if (!tmp.textContent.trim() && !solHtml.includes('<img')) {
                    solHtml = 'No detailed solution provided.';
                }

                solBox.innerHTML = `<div class="sol-head"><strong style="color:var(--success);">💡 Detailed Solution</strong><a href="https://t.me/Spartans_Prep" target="_blank" class="tg-btn" style="padding:4px 10px; font-size:0.74rem;">Ask Doubt</a></div><div>${solHtml}</div>`;
                if (s.mode === 'review') {
                    solBtn.classList.remove('hidden');
                    solBtn.innerText = s.showSol ? 'Hide Solution' : 'View Solution';
                    solBox.classList.toggle('hidden', !s.showSol);
                } else {
                    solBtn.classList.add('hidden');
                    solBox.classList.remove('hidden');
                }
            } else {
                solBtn.classList.add('hidden');
                solBox.classList.add('hidden');
            }

            syncPalette();
            syncQuizPalette(index);
            if (window.MathJax && MathJax.typesetPromise) {
                MathJax.typesetPromise([document.getElementById('q-text'), optsCon, solBox]).catch(() => {});
            }
        }

        function selOpt(idx) {
            if (s.mode === 'review') return;
            s.res[s.idx].opt = idx;
            s.res[s.idx].stat = (s.res[s.idx].stat === 'mark' || s.res[s.idx].stat === 'ansmark') ? 'ansmark' : 'ans';
            loadQ(s.idx);
        }
        function selOptQuiz(idx) {
            if (lastQTime !== null) {
                s.res[s.idx].timeSpent += Math.floor((Date.now() - lastQTime) / 1000);
                lastQTime = Date.now();
            }
            s.res[s.idx].opt = idx;
            s.res[s.idx].stat = 'ans';
            loadQ(s.idx);
        }
        function clearAns() { s.res[s.idx].opt = null; s.res[s.idx].stat = 'notans'; loadQ(s.idx); }
        function markAns() { s.res[s.idx].stat = s.res[s.idx].opt !== null ? 'ansmark' : 'mark'; nextQ(true); }
        function nextQ(skip = false) {
            if (s.mode === 'test' && !skip && s.res[s.idx].opt !== null && s.res[s.idx].stat !== 'ansmark') s.res[s.idx].stat = 'ans';
            if (s.mode === 'review' && s.reviewFilter !== 'all') {
                for (let i = s.idx + 1; i < s.qs.length; i++) if (getQuestionStatus(i) === s.reviewFilter) { loadQ(i); return; }
                return;
            }
            if (s.idx < s.qs.length - 1) loadQ(s.idx + 1);
        }
        function prevQ() {
            if (s.mode === 'review' && s.reviewFilter !== 'all') {
                for (let i = s.idx - 1; i >= 0; i--) if (getQuestionStatus(i) === s.reviewFilter) { loadQ(i); return; }
                return;
            }
            if (s.idx > 0) loadQ(s.idx - 1);
        }

        function syncPalette() {
            const c = { ans: 0, mark: 0, notvis: 0, ansmark: 0, notans: 0 };
            s.qs.forEach((_, i) => {
                const btn = document.getElementById(`pal-${i}`);
                if (!btn) return;
                btn.className = 'shape pal-btn';
                if (s.mode === 'test') {
                    const st = s.res[i].stat;
                    btn.classList.add(`s-${st}`);
                    c[st]++;
                } else {
                    const st = getQuestionStatus(i);
                    btn.classList.add(st === 'skipped' ? 's-unatt-review' : (st === 'correct' ? 's-correct-review' : 's-wrong-review'));
                    if (s.reviewFilter !== 'all' && st !== s.reviewFilter) btn.classList.add('filtered-out');
                }
                if (i === s.idx) btn.classList.add('active-q');
            });
            if (s.mode === 'test') {
                document.getElementById('c-ans').innerText = c.ans;
                document.getElementById('c-notans').innerText = c.notans;
                document.getElementById('c-notvis').innerText = c.notvis;
                document.getElementById('c-mark').innerText = c.mark;
                document.getElementById('c-ansmark').innerText = c.ansmark;
            }
        }

        function syncQuizPalette(index) {
            if (s.examMode !== 'quiz') return;
            document.getElementById('quiz-progress-text').innerText = `${index + 1} of ${s.qs.length}`;
            document.getElementById('quiz-progress-bar').style.width = `${((index + 1) / s.qs.length) * 100}%`;
            s.qs.forEach((q, i) => {
                const btn = document.getElementById(`qpal-${i}`);
                if (!btn) return;
                btn.className = 'quiz-pal-btn';
                if (s.res[i].opt !== null) btn.classList.add(s.res[i].opt === (parseInt(q.answer, 10) || 1) - 1 ? 'correct' : 'wrong');
                if (s.mode === 'review' && s.reviewFilter !== 'all' && getQuestionStatus(i) !== s.reviewFilter) btn.style.opacity = '0.3';
                else btn.style.opacity = '1';
                if (i === index) btn.classList.add('active');
            });
            document.getElementById('btn-q-next').innerText = (s.mode === 'review' || s.res[index].opt !== null) ? 'Next →' : 'Skip →';
            document.getElementById('btn-q-submit').classList.toggle('hidden', s.mode === 'review');
            const palBtn = document.getElementById(`qpal-${index}`);
            if (palBtn) palBtn.scrollIntoView({ behavior: 'smooth', inline: 'center', block: 'nearest' });
        }

        function toggleSolution() { s.showSol = !s.showSol; loadQ(s.idx); }
        function toggleReattempt() { s.isReattempt = document.getElementById('reattempt-toggle').checked; loadQ(s.idx); }
        function toggleFullscreen() {
            if (!document.fullscreenElement) document.documentElement.requestFullscreen().catch(() => {});
            else document.exitFullscreen().catch(() => {});
        }

        function startClock() {
            clearInterval(s.timer);
            const timerEl = document.getElementById('timer-text');
            const timerPill = document.getElementById('timer-ui');
            timerEl.innerText = formatHMS(s.time);
            timerPill.classList.toggle('low-time', s.time <= 60);
            s.timer = setInterval(() => {
                if (s.time <= 0) { clearInterval(s.timer); submitExam(); return; }
                s.time--;
                timerEl.innerText = formatHMS(s.time);
                timerPill.classList.toggle('low-time', s.time <= 60);
                if (s.mode === 'test' && lastQTime !== null) {
                    let cur = Math.floor((Date.now() - lastQTime) / 1000);
                    if (s.examMode === 'quiz' && s.res[s.idx].opt !== null) cur = 0;
                    const tot = (s.res[s.idx].timeSpent || 0) + cur;
                    document.getElementById('q-time-display').innerText = `⏱ ${String(Math.floor(tot / 60)).padStart(2, '0')}:${String(tot % 60).padStart(2, '0')}`;
                }
            }, 1000);
        }

        function openSubmitModal() {
            if (window.innerWidth <= 768) {
                const sidebar = document.querySelector('.sidebar');
                if (sidebar.classList.contains('show-mobile')) toggleMobilePalette();
            }
            let ans = 0, mark = 0, unatt = 0;
            s.qs.forEach((_, i) => {
                if (s.res[i].opt !== null) ans++; else unatt++;
                if (s.res[i].stat === 'mark' || s.res[i].stat === 'ansmark') mark++;
            });
            document.getElementById('m-tot').innerText = s.qs.length;
            document.getElementById('m-ans').innerText = ans;
            document.getElementById('m-mark').innerText = mark;
            document.getElementById('m-notans').innerText = unatt;
            document.getElementById('submit-modal').classList.remove('hidden');
        }
        function closeSubmitModal() { document.getElementById('submit-modal').classList.add('hidden'); }
        function openAnalysisModal() { document.getElementById('analysis-modal').classList.remove('hidden'); }
        function closeAnalysisModal() { document.getElementById('analysis-modal').classList.add('hidden'); }

        function submitExam() {
            if (lastQTime !== null && s.mode === 'test') s.res[s.idx].timeSpent += Math.floor((Date.now() - lastQTime) / 1000);
            closeSubmitModal();
            clearInterval(s.timer);
            localStorage.removeItem(storageKey);

            let corr = 0, wrong = 0, att = 0, score = 0;
            s.qs.forEach((q, i) => {
                const opt = s.res[i].opt;
                const pos = getPosMark(q);
                const neg = getNegMark(q);
                if (opt !== null) {
                    att++;
                    if (opt === (parseInt(q.answer, 10) || 1) - 1) { corr++; score += pos; }
                    else { wrong++; score -= neg; }
                }
            });
            const total = s.qs.length || 1;
            const acc = att > 0 ? Math.round((corr / att) * 100) : 0;
            const timeTaken = Math.max(0, DEFAULT_TEST_TIME - s.time);

            document.getElementById('a-score').innerText = score.toFixed(2);
            document.getElementById('a-attempted').innerText = att;
            document.getElementById('a-unatt').innerText = s.qs.length - att;
            document.getElementById('a-total').innerText = s.qs.length;
            document.getElementById('a-corr').innerText = corr;
            document.getElementById('a-wrong').innerText = wrong;
            document.getElementById('a-acc').innerText = acc + '%';
            document.getElementById('a-time').innerText = `${String(Math.floor(timeTaken / 60)).padStart(2, '0')}:${String(timeTaken % 60).padStart(2, '0')}`;

            const cDeg = (corr / total) * 360;
            const wDeg = ((corr + wrong) / total) * 360;
            document.getElementById('donut-chart').style.background = `conic-gradient(var(--success) 0deg ${cDeg}deg, var(--danger) ${cDeg}deg ${wDeg}deg, var(--rim-subtle) ${wDeg}deg 360deg)`;

            s.mode = 'review';
            s.reviewFilter = 'all';
            document.querySelectorAll('.filter-pill').forEach(p => p.classList.toggle('active', p.dataset.filter === 'all'));
            document.getElementById('test-actions').classList.add('hidden');
            document.getElementById('sidebar-foot').classList.add('hidden');
            document.getElementById('test-legend').classList.add('hidden');
            document.getElementById('quiz-actions').classList.add('hidden');
            document.getElementById('review-nav-bar').classList.remove('hidden');
            document.getElementById('review-filter-bar').classList.remove('hidden');
            document.getElementById('hdr-analysis-btn').classList.remove('hidden');

            loadQ(0);
            openAnalysisModal();
        }

        function reattemptFullTest() {
            if (!confirm("Are you sure you want to re-take this test? Your previous state will be cleared.")) return;
            closeAnalysisModal();
            localStorage.removeItem(storageKey);
            s.mode = 'test';
            s.isReattempt = false;
            s.showSol = false;
            s.reviewFilter = 'all';
            document.getElementById('reattempt-toggle').checked = false;
            document.getElementById('review-nav-bar').classList.add('hidden');
            document.getElementById('review-filter-bar').classList.add('hidden');
            document.getElementById('hdr-analysis-btn').classList.add('hidden');
            document.getElementById('sidebar-foot').classList.remove('hidden');
            document.getElementById('test-legend').classList.remove('hidden');
            initData(false);
        }

        function shareOnTelegram() {
            const testTitle = document.getElementById('test-title').innerText || 'Quiz';
            const msg = `🏆 *${testTitle}*\n👤 Student: ${s.name}\n🎯 Score: ${document.getElementById('a-score').innerText} | Accuracy: ${document.getElementById('a-acc').innerText}\n✅ Correct: ${document.getElementById('a-corr').innerText} | ❌ Wrong: ${document.getElementById('a-wrong').innerText}\n\nPowered by *LEO MEDIA DOWNLOADER* ✦`;
            window.open(`https://t.me/share/url?url=https://t.me/durov&text=${encodeURIComponent(msg)}`, '_blank');
        }

        function downloadResponseCard() {
            const testTitle = document.getElementById('test-title').innerText || 'Mock Test';
            let htmlOut = `<!DOCTYPE html><html><head><meta charset="UTF-8"><title>Response Card - ${s.name}</title>
            <style>body{font-family:sans-serif;background:#f8fafc;color:#1e293b;padding:24px;line-height:1.6;} .q{background:#fff;padding:16px;border-radius:12px;border:1px solid #e2e8f0;margin-bottom:14px;page-break-inside:avoid;} .opt{padding:8px 12px;margin:5px 0;border:1px solid #e2e8f0;border-radius:8px;display:flex;gap:10px;align-items:flex-start;} .ok{background:#ecfdf5;border-color:#10b981;} .bad{background:#fff1f2;border-color:#f43f5e;} .sol{margin-top:10px;padding:12px;background:#f1f5f9;border-left:4px solid #10b981;border-radius:8px;} img{max-width:100%;height:auto;border-radius:8px;}</style></head><body>
            <h1>${testTitle}</h1><h3>Student: ${s.name}</h3><p>Score: <strong>${document.getElementById('a-score').innerText}</strong> | Accuracy: <strong>${document.getElementById('a-acc').innerText}</strong> | Correct: <strong>${document.getElementById('a-corr').innerText}</strong> | Wrong: <strong>${document.getElementById('a-wrong').innerText}</strong></p>`;
            s.qs.forEach((q, i) => {
                const opt = s.res[i].opt;
                const cIdx = (parseInt(q.answer, 10) || 1) - 1;
                htmlOut += `<div class="q"><div><strong>No. ${i + 1}.</strong> ${q.question || ''}</div>`;
                for (let j = 1; j <= 10; j++) {
                    const txt = q[`option_${j}`] || '';
                    const img = q[`option_image_${j}`] ? `<br><img src="${q[`option_image_${j}`]}">` : '';
                    if (!txt && !img) continue;
                    const oIdx = j - 1;
                    htmlOut += `<div class="opt ${oIdx === cIdx ? 'ok' : (opt === oIdx ? 'bad' : '')}"><strong>${String.fromCharCode(65 + oIdx)}.</strong><div>${txt}${img}${opt === oIdx ? ' <strong>[Your Answer]</strong>' : ''}</div></div>`;
                }
                let solHtml = q.solution_text || '';
                if (q.solution_image_1) solHtml += `<br><img src="${q.solution_image_1}">`;
                if (q.solution_image_2) solHtml += `<br><img src="${q.solution_image_2}">`;
                if (!solHtml.trim()) solHtml = 'No detailed solution provided.';
                htmlOut += `<div class="sol"><strong>Solution:</strong> ${solHtml}</div></div>`;
            });
            htmlOut += `<script>window.onload=function(){window.print();}<\/script></body></html>`;
            const blob = new Blob([htmlOut], { type: 'text/html' });
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = `Response_Card_${s.name.replace(/\s+/g, '_')}.html`;
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            URL.revokeObjectURL(url);
        }
    </script>
</body>

</html>"""

    return (
        template.replace("__SAFE_TITLE__", safe_title)
        .replace("__TOTAL_SECONDS__", str(total_seconds))
        .replace("__TEST_DATA_JSON__", test_data_json)
    )
