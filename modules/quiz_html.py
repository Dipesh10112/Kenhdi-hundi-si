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
    clean_subject = "" if subject_name.strip().lower() in ("", "quizzes & tests", "general") else subject_name.strip()

    for idx, q in enumerate(questions, start=1):
        if not isinstance(q, dict):
            continue

        q_html = _clean_quiz_html_fragment(
            q.get("question")
            or q.get("question_title")
            or q.get("ques")
            or q.get("question_eng")
            or q.get("question_hindi")
            or q.get("title")
            or f"Question {idx}"
        )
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

        q_subj = str(q.get("subject") or q.get("subject_name") or clean_subject or "").strip()
        if q_subj:
            item_out["subject"] = q_subj
        if q.get("topic"):
            item_out["topic"] = str(q.get("topic")).strip()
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
                ("option_1", "option1", "opt1", "a", "option_a"),
                ("option_2", "option2", "opt2", "b", "option_b"),
                ("option_3", "option3", "opt3", "c", "option_c"),
                ("option_4", "option4", "opt4", "d", "option_d"),
                ("option_5", "option5", "opt5", "e", "option_e"),
                ("option_6", "option6", "opt6", "f", "option_f"),
                ("option_7", "option7", "opt7", "g", "option_g"),
                ("option_8", "option8", "opt8", "h", "option_h"),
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
    """Builds a self-contained website-style CBT Test & Quiz HTML file matching the attached template."""
    safe_title = html.escape(quiz_title)
    normalized_qs = _normalize_quiz_questions_for_template(questions, subject_name=subject_name, quiz_id=quiz_id)
    total_seconds = (int(duration_minutes) * 60) if (duration_minutes and int(duration_minutes) > 0) else max(300, len(normalized_qs) * 60)
    test_data_json = json.dumps(normalized_qs, ensure_ascii=False).replace("</", "<\\/")

    template = """<!DOCTYPE html>
<html lang="en">

<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>__SAFE_TITLE__</title>

    <script>
        window.MathJax = { tex: { inlineMath: [['\\\\(', '\\\\)']], displayMath: [['\\\\[', '\\\\]']] }, startup: { typeset: false } };
    </script>
    <script id="MathJax-script" async src="https://cdn.jsdelivr.net/npm/mathjax@3/es5/tex-mml-chtml.js"></script>

    <style>
        :root {
            --bg-body: #f1f5f9;
            --bg-surface: #ffffff;
            --text-main: #1e293b;
            --text-muted: #64748b;
            --border-light: #e2e8f0;
            --border-dark: #cbd5e1;
            --brand-dark: #0f172a;
            --brand-blue: #2563eb;
            --brand-light: #eff6ff;
            --status-ans: #22c55e;
            --status-notans: #ef4444;
            --status-notvis: #ffffff;
            --status-mark: #8b5cf6;
            --status-correct: #22c55e;
            --status-wrong: #ef4444;
        }

        * {
            box-sizing: border-box;
            margin: 0;
            padding: 0;
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;
        }

        body {
            background-color: var(--bg-body);
            color: var(--text-main);
            height: 100vh;
            overflow: hidden;
            display: flex;
            flex-direction: column;
        }

        .hidden {
            display: none !important;
        }

        .flex {
            display: flex;
        }

        .flex-col {
            display: flex;
            flex-direction: column;
        }

        .items-center {
            align-items: center;
        }

        .justify-between {
            justify-content: space-between;
        }

        .gap-2 {
            gap: 0.5rem;
        }

        .gap-4 {
            gap: 1rem;
        }

        .w-full {
            width: 100%;
        }

        button {
            padding: 0.5rem 1rem;
            border: none;
            border-radius: 4px;
            cursor: pointer;
            font-weight: 600;
            font-size: 0.85rem;
            transition: all 0.2s;
        }

        button:disabled {
            opacity: 0.5;
            cursor: not-allowed;
        }

        .btn-primary {
            background-color: var(--brand-dark);
            color: white;
        }

        .btn-outline-blue {
            background: transparent;
            border: 1px solid var(--brand-blue);
            color: var(--brand-blue);
        }

        .btn-outline-red {
            background: transparent;
            border: 1px solid var(--status-wrong);
            color: var(--status-wrong);
        }

        .btn-light {
            background-color: #f8fafc;
            border: 1px solid var(--border-dark);
            color: var(--text-main);
        }

        .btn-orange {
            background-color: #f59e0b;
            color: white;
        }

        #instruction-screen {
            position: fixed;
            top: 0;
            left: 0;
            width: 100%;
            height: 100%;
            background: #f4f4f4;
            z-index: 50;
            overflow-y: auto;
            display: flex;
            align-items: flex-start;
            justify-content: center;
            padding: 2rem 1rem;
        }

        .inst-card {
            background: var(--bg-surface);
            border-radius: 8px;
            box-shadow: 0 10px 25px rgba(0, 0, 0, 0.1);
            width: 100%;
            max-width: 900px;
            overflow: hidden;
            display: flex;
            flex-direction: column;
            border: 1px solid var(--border-dark);
        }

        .inst-header {
            padding: 1rem 2rem;
            background: #232f3e;
            color: white;
            display: flex;
            align-items: center;
            gap: 1rem;
            font-weight: 600;
            font-size: 1.2rem;
        }

        .inst-content {
            padding: 2rem;
            flex: 1;
            color: #333;
            font-family: Arial, sans-serif;
        }

        .inst-content h3 {
            font-size: 1.1rem;
            margin-top: 1.5rem;
            margin-bottom: 0.8rem;
            text-decoration: underline;
            color: #d32f2f;
        }

        .inst-content p,
        .inst-content li {
            line-height: 1.6;
            font-size: 0.95rem;
            margin-bottom: 0.6rem;
        }

        .inst-content ol {
            margin-left: 1.5rem;
        }

        .inst-content ul {
            list-style: none;
            padding-left: 0;
            margin-top: 1rem;
        }

        .palette-instruction {
            display: flex;
            align-items: center;
            gap: 1rem;
            margin-bottom: 0.8rem;
            font-size: 0.95rem;
        }

        .palette-instruction .shape {
            width: 30px;
            height: 30px;
            flex-shrink: 0;
            font-size: 0.85rem;
        }

        .name-setup {
            margin-top: 2rem;
            padding: 1.5rem;
            background: #f8fafc;
            border: 1px solid var(--border-dark);
            border-radius: 6px;
        }

        .name-setup label {
            font-weight: bold;
            font-size: 1rem;
            display: block;
            margin-bottom: 0.5rem;
        }

        .name-setup input {
            width: 100%;
            max-width: 400px;
            padding: 0.6rem 1rem;
            border: 1px solid #ccc;
            border-radius: 4px;
            font-size: 1rem;
            outline: none;
        }

        .name-setup input:focus {
            border-color: #232f3e;
        }

        .inst-footer {
            padding: 1rem 2rem;
            border-top: 1px solid var(--border-light);
            background: #f1f1f1;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }

        .checkbox-container {
            display: flex;
            align-items: center;
            gap: 10px;
            font-size: 0.9rem;
            font-weight: bold;
            cursor: pointer;
        }

        .checkbox-container input {
            transform: scale(1.2);
            cursor: pointer;
        }

        .app-header {
            height: 50px;
            background: var(--bg-surface);
            border-bottom: 1px solid var(--border-light);
            display: flex;
            align-items: center;
            justify-content: space-between;
            padding: 0 1rem;
            flex-shrink: 0;
        }

        .timer-block {
            display: flex;
            flex-direction: column;
            align-items: center;
        }

        .timer-digits {
            display: flex;
            gap: 3px;
            font-family: monospace;
            font-weight: bold;
            font-size: 1rem;
            align-items: center;
        }

        .t-box {
            background: #475569;
            color: white;
            padding: 2px 5px;
            border-radius: 3px;
        }

        .section-bar {
            height: 40px;
            background: var(--bg-surface);
            display: flex;
            align-items: center;
            padding: 0 1rem;
            border-bottom: 1px solid var(--border-light);
        }

        .sec-tab {
            background: var(--brand-dark);
            color: white;
            padding: 8px 16px;
            border-radius: 4px 4px 0 0;
            font-size: 0.85rem;
            font-weight: 600;
            align-self: flex-end;
            margin-top: auto;
        }

        .main-body {
            display: flex;
            flex: 1;
            overflow: hidden;
            flex-direction: row;
        }

        .q-pane {
            flex: 1;
            display: flex;
            flex-direction: column;
            background: var(--bg-surface);
            overflow: hidden;
        }

        .q-toolbar {
            padding: 0.8rem 1.5rem;
            border-bottom: 1px solid var(--border-light);
            display: flex;
            justify-content: space-between;
            align-items: center;
            background: #f8fafc;
            flex-wrap: wrap;
            gap: 1rem;
        }

        .q-scroll {
            flex: 1;
            overflow-y: auto;
            padding: 2rem;
        }

        .q-text {
            font-size: 1.05rem;
            line-height: 1.6;
            margin-bottom: 1.5rem;
        }

        .q-text img {
            max-width: 100%;
        }

        .opt-row {
            display: flex;
            align-items: center;
            gap: 1rem;
            padding: 0.8rem 1rem;
            border: 1px solid var(--border-dark);
            border-radius: 6px;
            cursor: pointer;
            transition: 0.1s;
            margin-bottom: 0.8rem;
            position: relative;
        }

        .opt-row.selected {
            border-color: var(--brand-blue);
            background: var(--brand-light);
        }

        .opt-row.is-correct {
            border-color: var(--status-correct) !important;
            background: #f0fdf4 !important;
        }

        .opt-row.is-wrong {
            border-color: var(--status-wrong) !important;
            background: #fef2f2 !important;
        }

        .opt-row img {
            max-width: 100%;
        }

        .badge-original {
            background: #e2e8f0;
            color: #475569;
            font-size: 0.7rem;
            font-weight: bold;
            padding: 2px 6px;
            border-radius: 4px;
            text-transform: uppercase;
            margin-left: 10px;
        }

        .solution-box {
            margin-top: 1rem;
            padding: 1.5rem;
            border: 1px solid var(--border-dark);
            border-left: 4px solid var(--status-correct);
            border-radius: 4px;
            background: #f8fafc;
            line-height: 1.6;
        }

        .solution-box img {
            max-width: 100%;
        }

        .review-nav {
            padding: 1rem 1.5rem;
            border-top: 1px solid var(--border-light);
            display: flex;
            justify-content: space-between;
            align-items: center;
            background: var(--bg-surface);
            flex-wrap: wrap;
            gap: 1rem;
        }

        .sidebar {
            width: 340px;
            background: #e2e8f0;
            display: flex;
            flex-direction: column;
            border-left: 1px solid var(--border-dark);
            flex-shrink: 0;
            overflow-y: auto;
        }

        .user-card {
            padding: 0.8rem 1rem;
            background: #dbeafe;
            display: flex;
            align-items: center;
            justify-content: space-between;
            border-bottom: 1px solid var(--border-dark);
        }

        .legend-area,
        .review-stats {
            padding: 1rem;
            background: var(--bg-surface);
            border-bottom: 1px solid var(--border-dark);
            font-size: 0.75rem;
            font-weight: 500;
        }

        .legend-area {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 0.8rem;
        }

        .shape {
            width: 28px;
            height: 28px;
            display: flex;
            align-items: center;
            justify-content: center;
            color: white;
            font-weight: bold;
            font-size: 0.75rem;
            box-shadow: 0 1px 2px rgba(0, 0, 0, 0.2);
        }

        .s-ans {
            background: var(--status-ans);
            clip-path: polygon(0 0, 100% 0, 100% 75%, 50% 100%, 0 75%);
        }

        .s-notans {
            background: var(--status-notans);
            clip-path: polygon(0 0, 100% 0, 100% 75%, 50% 100%, 0 75%);
        }

        .s-notvis {
            background: var(--status-notvis);
            color: var(--text-main);
            border: 1px solid #cbd5e1;
            border-radius: 4px;
            box-shadow: none;
        }

        .s-mark {
            background: var(--status-mark);
            border-radius: 50%;
        }

        .s-ansmark {
            background: var(--status-mark);
            border-radius: 50%;
            position: relative;
        }

        .s-ansmark::after {
            content: '';
            position: absolute;
            bottom: 0;
            right: 0;
            width: 8px;
            height: 8px;
            background: var(--status-ans);
            border-radius: 50%;
            border: 1px solid white;
        }

        .s-correct-review {
            background: var(--status-correct) !important;
            color: white !important;
            border-radius: 4px !important;
            border: none !important;
            clip-path: none !important;
        }

        .s-wrong-review {
            background: var(--status-wrong) !important;
            color: white !important;
            border-radius: 4px !important;
            border: none !important;
            clip-path: none !important;
        }

        .s-unatt-review {
            background: #cbd5e1 !important;
            color: #333 !important;
            border-radius: 4px !important;
            border: 1px solid #94a3b8 !important;
            clip-path: none !important;
            box-shadow: none !important;
        }

        .pal-grid {
            padding: 1rem;
            display: grid;
            grid-template-columns: repeat(5, 1fr);
            gap: 10px;
            flex: 1;
            align-content: start;
        }

        .pal-btn {
            padding: 0;
            border: none;
            cursor: pointer;
            outline: none;
            margin: 0 auto;
        }

        .pal-btn.active-q {
            box-shadow: 0 0 0 2px #0f172a;
            border-radius: 4px;
        }

        .sidebar-actions {
            padding: 1rem;
            background: #e2e8f0;
            border-top: 1px solid var(--border-dark);
            display: flex;
            flex-direction: column;
            gap: 0.5rem;
        }

        .modal-wrap {
            position: fixed;
            top: 0;
            left: 0;
            width: 100%;
            height: 100%;
            background: rgba(0, 0, 0, 0.5);
            display: flex;
            align-items: center;
            justify-content: center;
            z-index: 100;
        }

        .modal-box {
            background: var(--bg-surface);
            border-radius: 8px;
            width: 90%;
            max-width: 850px;
            overflow: hidden;
        }

        .modal-head {
            padding: 1rem 1.5rem;
            border-bottom: 1px solid var(--border-light);
            display: flex;
            justify-content: space-between;
            font-weight: 600;
            font-size: 1.1rem;
        }

        .modal-body {
            padding: 1.5rem;
            overflow-x: auto;
        }

        .sum-table {
            width: 100%;
            border-collapse: collapse;
            text-align: center;
        }

        .sum-table th,
        .sum-table td {
            padding: 1rem;
            border-bottom: 1px solid var(--border-light);
        }

        .modal-foot {
            padding: 1rem 1.5rem;
            border-top: 1px solid var(--border-light);
            text-align: right;
            background: #f8fafc;
        }

        .analysis-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
            gap: 1rem;
            margin-bottom: 1.5rem;
            text-align: center;
        }

        .a-card {
            background: var(--bg-body);
            padding: 1.5rem;
            border-radius: 8px;
            border: 1px solid var(--border-light);
        }

        .a-card h2 {
            font-size: 2rem;
            margin-bottom: 0.5rem;
        }

        @media (max-width: 768px) {
            body,
            .app-container {
                height: auto !important;
                overflow: visible !important;
            }

            .main-body {
                flex-direction: column;
                overflow: visible;
                height: auto;
            }

            .q-pane {
                flex: none;
                height: auto;
                border-bottom: 2px solid var(--border-dark);
                overflow: visible;
                display: block;
            }

            .q-scroll {
                overflow: visible;
                height: auto;
                flex: none;
            }

            .sidebar {
                position: fixed;
                top: 0;
                right: -100%;
                width: 85%;
                max-width: 340px;
                height: 100vh !important;
                z-index: 1000;
                transition: right 0.3s ease;
                display: flex;
            }

            .sidebar.show-mobile {
                right: 0;
            }

            .mobile-overlay {
                display: none;
                position: fixed;
                top: 0;
                left: 0;
                width: 100vw;
                height: 100vh;
                background: rgba(0, 0, 0, 0.5);
                z-index: 999;
            }

            .mobile-overlay.show-mobile {
                display: block;
            }

            #mobile-pal-btn {
                display: inline-block !important;
            }

            .pal-grid {
                max-height: calc(100vh - 200px);
                overflow-y: auto;
            }

            .q-toolbar {
                flex-direction: column;
                align-items: flex-start;
            }

            #test-actions {
                width: 100%;
                display: flex;
                flex-wrap: wrap;
            }

            #test-actions button {
                flex: 1;
            }

            .app-header {
                height: auto;
                padding: 1rem;
                flex-direction: column;
                gap: 1rem;
                text-align: center;
            }

            #instruction-screen {
                align-items: flex-start;
            }

            .inst-card {
                height: auto;
                min-height: 100vh;
                border-radius: 0;
            }

            .inst-footer {
                flex-direction: column;
                gap: 1rem;
            }

            .inst-footer button {
                width: 100%;
            }
        }

        .btn-sec-tab {
            padding: 6px 12px;
            border: 1px solid #cbd5e1;
            background: white;
            border-radius: 4px;
            cursor: pointer;
            font-weight: 500;
            color: #475569;
            transition: 0.2s;
            font-size: 0.9rem;
        }

        .btn-sec-tab:hover {
            background: #f1f5f9;
        }

        .btn-sec-tab.active {
            background: #2563eb;
            color: white;
            border-color: #2563eb;
        }

        .quiz-pal-btn.active {
            background: #0f172a !important;
            color: white !important;
            border-color: #0f172a !important;
        }

        .quiz-pal-btn.correct {
            background: #bbf7d0 !important;
            color: #166534 !important;
            border-color: #bbf7d0 !important;
        }

        .quiz-pal-btn.wrong {
            background: #fecaca !important;
            color: #991b1b !important;
            border-color: #fecaca !important;
        }

        .opt-badge {
            position: absolute;
            top: -10px;
            right: 20px;
            padding: 2px 8px;
            font-size: 0.75rem;
            font-weight: bold;
            border-radius: 10px;
            background: white;
        }

        .opt-badge.correct {
            color: #16a34a;
            border: 1px solid #16a34a;
        }

        .opt-badge.wrong {
            color: #dc2626;
            border: 1px solid #dc2626;
        }
    </style>
</head>

<body>
    <div id="instruction-screen">
        <div class="inst-card">
            <div class="inst-header">
                <img src="https://i.ibb.co/pB02tRs3/image.png" alt="Logo"
                    style="width: 35px; height: 35px; border-radius: 4px; background: white; padding: 2px;">
                Please read the instructions carefully
            </div>

            <div class="inst-content">
                <h3>General Instructions:</h3>
                <div id="dynamic-exam-info"></div>
                <ol>
                    <li>The clock will be set at the server. The countdown timer in the top right corner of screen will
                        display the remaining time available for you to complete the examination.</li>
                    <li>The Question Palette displayed on the right side of screen will show the status of each question
                        using one of the following symbols:
                        <ul>
                            <li class="palette-instruction">
                                <div class="shape s-notvis">1</div>
                                <span>You have not visited the question yet.</span>
                            </li>
                            <li class="palette-instruction">
                                <div class="shape s-notans">2</div>
                                <span>You have not answered the question.</span>
                            </li>
                            <li class="palette-instruction">
                                <div class="shape s-ans">3</div>
                                <span>You have answered the question.</span>
                            </li>
                            <li class="palette-instruction">
                                <div class="shape s-mark">4</div>
                                <span>You have NOT answered the question, but have marked the question for
                                    review.</span>
                            </li>
                            <li class="palette-instruction">
                                <div class="shape s-ansmark">5</div>
                                <span>The question(s) "Answered and Marked for Review" will be considered for
                                    evaluation.</span>
                            </li>
                        </ul>
                    </li>
                </ol>

                <div class="name-setup">
                    <label for="student-name">Enter your name to begin:</label>
                    <input type="text" id="student-name" placeholder="" required autocomplete="off"
                        style="margin-bottom: 1rem;">

                    <label>Select Mode:</label>
                    <div style="display: flex; gap: 1rem; margin-top: 0.5rem; font-size: 1.1rem;">
                        <label
                            style="display:flex; align-items:center; gap:0.5rem; font-weight:normal; cursor:pointer;">
                            <input type="radio" name="exam-mode" value="test" checked
                                style="width:auto; transform:scale(1.2);"> Test Mode
                        </label>
                        <label
                            style="display:flex; align-items:center; gap:0.5rem; font-weight:normal; cursor:pointer;">
                            <input type="radio" name="exam-mode" value="quiz" style="width:auto; transform:scale(1.2);">
                            Quiz Mode
                        </label>
                    </div>
                </div>
            </div>

            <div class="inst-footer" style="flex-direction: column; align-items: stretch; gap: 1rem;">
                <div
                    style="background: #eff6ff; border: 1px solid #bfdbfe; border-radius: 8px; padding: 1rem; text-align: center;">
                    <p
                        style="margin: 0 0 0.8rem 0; font-size: 0.95rem; color: #1e3a8a; font-weight: 500; line-height: 1.4;">
                        📢 <strong>Join our Official Telegram Channel</strong> to get more free tests for <strong>SSC
                            📚, Defence 🎖️, Banking 🏦, Railway 🚇</strong> & other competitive exams! 🚀
                    </p>
                    <a href="https://t.me/durov" target="_blank"
                        style="display: inline-block; background: #2563eb; color: white; text-decoration: none; padding: 0.6rem 1.5rem; border-radius: 6px; font-weight: 500; transition: 0.2s;">
                        <svg viewBox="0 0 24 24" width="16" height="16"
                            style="vertical-align: text-bottom; margin-right: 5px; fill: currentColor;">
                            <path
                                d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm4.64 6.8c-.15 1.58-.8 5.42-1.13 7.19-.14.75-.42 1-.68 1.03-.58.05-1.02-.38-1.58-.75-.88-.58-1.38-.94-2.23-1.5-.99-.65-.35-1.01.22-1.59.15-.15 2.71-2.48 2.76-2.69.01-.03.01-.14-.07-.19-.08-.05-.19-.02-.27 0-.12.03-1.98 1.25-5.58 3.68-.53.36-1.01.54-1.44.53-.47-.01-1.38-.27-2.06-.49-.83-.27-1.49-.41-1.43-.87.03-.23.36-.48.97-.75 3.79-1.65 6.32-2.73 7.58-3.26 3.61-1.5 4.36-1.77 4.85-1.78.11 0 .35.03.49.14.12.09.15.22.16.33.01.07.01.16 0 .28z" />
                        </svg>
                        Join Telegram Channel
                    </a>
                </div>
                <div
                    style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 1rem;">
                    <label class="checkbox-container">
                        <input type="checkbox" id="agree-check">
                        I have read and understood the instructions.
                    </label>
                    <button class="btn-primary" id="start-btn" onclick="startTest()"
                        style="padding: 0.8rem 2rem; font-size: 1rem; cursor: pointer; transition: all 0.3s;">I
                        am ready to begin</button>
                </div>
            </div>
        </div>
    </div>

    <div class="mobile-overlay" id="mobile-overlay" onclick="toggleMobilePalette()"></div>

    <div id="app-container" class="hidden flex-col" style="height: 100vh;">
        <header class="app-header">
            <div class="header-left"><span id="test-title" style="font-weight: bold;">__SAFE_TITLE__</span></div>
            <div class="timer-block" id="timer-ui">
                <div style="font-size: 0.65rem; color: #64748b;">TIME LEFT</div>
                <div class="timer-digits">
                    <div class="t-box" id="t-h1">0</div>
                    <div class="t-box" id="t-h2">0</div> :
                    <div class="t-box" id="t-m1">0</div>
                    <div class="t-box" id="t-m2">0</div> :
                    <div class="t-box" id="t-s1">0</div>
                    <div class="t-box" id="t-s2">0</div>
                </div>
            </div>
            <div id="hdr-actions-test"><button class="btn-light" onclick="toggleFullscreen()">Fullscreen</button></div>
            <div id="hdr-actions-review" class="hidden gap-2">
                <button class="btn-light" onclick="toggleFullscreen()">Fullscreen</button>
                <button class="btn-primary" onclick="openAnalysisModal()">Analysis</button>
            </div>
        </header>

        <div class="section-bar">
            <div class="sec-tab" id="sec-name" style="display: none;"></div>
            <button id="mobile-pal-btn" class="btn-primary"
                style="display: none; margin-left: 10px; padding: 4px 10px; font-size: 0.8rem;"
                onclick="toggleMobilePalette()">☰ Palette</button>
            <div
                style="margin-left: auto; margin-right: 15px; font-size: 14px; font-weight: 600; color: #64748b; display: flex; gap: 10px; align-items: center;">
                <div style="color: #22c55e;" id="display-pos-mark">+1</div>
                <div style="color: #ef4444;" id="display-neg-mark">-0</div>
            </div>
        </div>

        <div class="main-body">
            <div class="q-pane" style="position: relative;">

                <div id="quiz-header" class="hidden"
                    style="padding: 1rem 1.5rem; background: var(--bg-surface); border-bottom: 1px solid var(--border-light);">
                    <div
                        style="display: flex; justify-content: space-between; font-size: 0.85rem; color: #64748b; margin-bottom: 0.5rem;">
                        <span>Progress</span>
                        <span id="quiz-progress-text">1 of 1</span>
                    </div>
                    <div
                        style="width: 100%; background: #e2e8f0; height: 6px; border-radius: 3px; margin-bottom: 1rem;">
                        <div id="quiz-progress-bar"
                            style="width: 0%; height: 100%; background: #8b5cf6; border-radius: 3px; transition: 0.3s;">
                        </div>
                    </div>
                    <div id="quiz-palette" style="display: flex; gap: 8px; overflow-x: auto; padding-bottom: 5px;">
                    </div>
                </div>

                <div id="section-tabs"
                    style="display:none; gap: 10px; padding: 10px 15px; background: #f8fafc; border-bottom: 1px solid #e2e8f0; overflow-x: auto; white-space: nowrap;">
                </div>
                <div class="q-toolbar">
                    <div style="display: flex; align-items: center; gap: 15px;">
                        <div class="q-number" id="q-no"
                            style="background:#e0e7ff; color:#3730a3; padding:4px 12px; border-radius:12px; font-weight:bold; font-size:0.85rem;">
                            No. 1</div>
                        <div id="q-time-display"
                            style="color:#64748b; font-weight:bold; display:none; font-size: 0.9rem;"></div>
                    </div>
                    <div class="flex items-center gap-4">
                        <div id="test-actions" class="flex gap-2">
                            <button class="btn-outline-red" onclick="clearAns()">Clear Response</button>
                            <button class="btn-outline-blue" onclick="markAns()">Mark & Save</button>
                            <button class="btn-primary" onclick="nextQ()">Save & Next</button>
                        </div>
                    </div>
                </div>

                <div class="q-scroll">
                    <div class="q-text" id="q-text"></div>
                    <div class="options-grid" id="opt-container"></div>
                    <div class="flex items-center" style="margin-top:1.5rem;">
                        <button id="btn-solution" class="btn-primary hidden" onclick="toggleSolution()">View
                            Solution</button>
                    </div>
                    <div id="sol-box" class="solution-box hidden"></div>
                </div>

                <div id="quiz-actions" class="hidden"
                    style="padding: 1rem 1.5rem; border-top: 1px solid var(--border-light); display: flex; justify-content: space-between; align-items: center; background: #f8fafc;">
                    <div style="display: flex; gap: 10px;">
                        <button class="btn-light" onclick="prevQ()" id="btn-q-prev"
                            style="border-radius: 20px; padding: 0.5rem 1.2rem;">Previous</button>
                        <button class="btn-light" onclick="openSubmitModal()" id="btn-q-submit"
                            style="border-radius: 20px; padding: 0.5rem 1.2rem;">Submit Quiz</button>
                    </div>
                    <button class="btn-primary" onclick="nextQ()" id="btn-q-next"
                        style="background-color: #e11d48; border-radius: 20px; padding: 0.5rem 1.5rem;">Skip ></button>
                </div>

                <div class="review-nav hidden" id="review-nav-bar">
                    <button class="btn-light" onclick="prevQ()" id="btn-r-prev">Previous</button>
                    <div class="flex items-center gap-2 font-bold">
                        Re-attempt <input type="checkbox" id="reattempt-toggle" onchange="toggleReattempt()">
                    </div>
                    <button class="btn-primary" onclick="nextQ()" id="btn-r-next">Next</button>
                </div>
            </div>

            <div class="sidebar">
                <div class="user-card">
                    <div class="flex items-center gap-2">
                        <div style="width:35px;height:35px;background:#2563eb;color:white;border-radius:50%;display:flex;align-items:center;justify-content:center;font-weight:bold;"
                            id="u-avatar">U</div>
                        <div style="font-weight:600;" id="u-name">User</div>
                    </div>
                    <button class="btn-close"
                        style="background:none;border:none;font-size:1.5rem;cursor:pointer;display:none;"
                        id="mobile-close-btn" onclick="toggleMobilePalette()">&times;</button>
                </div>

                <div class="legend-area" id="test-legend">
                    <div class="flex items-center gap-2">
                        <div class="shape s-ans" id="c-ans">0</div> Answered
                    </div>
                    <div class="flex items-center gap-2">
                        <div class="shape s-mark" id="c-mark">0</div> Marked
                    </div>
                    <div class="flex items-center gap-2">
                        <div class="shape s-notvis" id="c-notvis">0</div> Not Visited
                    </div>
                    <div class="flex items-center gap-2">
                        <div class="shape s-ansmark" id="c-ansmark">0</div> Marked & Ans
                    </div>
                </div>

                <div class="pal-grid" id="palette"></div>
                <div class="sidebar-actions" id="sidebar-foot">
                    <button class="btn-primary" style="width:100%; padding:0.8rem;" onclick="openSubmitModal()">Submit
                        Test</button>
                </div>
            </div>
        </div>
    </div>

    <div id="submit-modal" class="modal-wrap hidden">
        <div class="modal-box">
            <div class="modal-head">Review test before submit<button class="btn-close"
                    style="background:none;border:none;font-size:1.2rem;cursor:pointer;"
                    onclick="closeSubmitModal()">&times;</button></div>
            <div class="modal-body">
                <table class="sum-table">
                    <tr>
                        <th>Total</th>
                        <th>Answered</th>
                        <th>Not Answered</th>
                    </tr>
                    <tr>
                        <td id="m-tot">0</td>
                        <td id="m-ans">0</td>
                        <td id="m-notans">0</td>
                    </tr>
                </table>
            </div>
            <div class="modal-foot"><button class="btn-primary" onclick="submitExam()">Confirm Submit</button></div>
        </div>
    </div>

    <div id="analysis-modal" class="modal-wrap hidden">
        <div class="modal-box" style="max-width: 600px;">
            <div class="modal-head">Performance Analysis<button class="btn-close"
                    style="background:none;border:none;font-size:1.2rem;cursor:pointer;"
                    onclick="closeAnalysisModal()">&times;</button></div>
            <div class="modal-body">
                <div class="analysis-grid">
                    <div class="a-card">
                        <h2 style="color:#2563eb;" id="a-score">0</h2>
                        <p>Score</p>
                    </div>
                    <div class="a-card">
                        <h2 id="a-attempted">0</h2>
                        <p>Attempted</p>
                    </div>
                    <div class="a-card">
                        <h2 style="color:#22c55e;" id="a-corr">0</h2>
                        <p>Correct</p>
                    </div>
                    <div class="a-card">
                        <h2 style="color:#ef4444;" id="a-wrong">0</h2>
                        <p>Wrong</p>
                    </div>
                </div>
            </div>
            <div class="modal-foot" style="display: flex; justify-content: flex-end; gap: 10px; flex-wrap: wrap;">
                <button class="btn-primary" id="btn-detailed-solution"
                    onclick="closeAnalysisModal(); document.getElementById('quiz-actions').classList.remove('hidden');"
                    style="display: none;">Detailed Solution</button>
                <button class="btn-primary" onclick="shareOnTelegram()"
                    style="background: #229ed9; border-color: #229ed9; color: white; display: flex; align-items: center; gap: 5px;">
                    <svg viewBox="0 0 24 24" width="16" height="16" style="fill: currentColor; vertical-align: middle;">
                        <path
                            d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm4.64 6.8c-.15 1.58-.8 5.42-1.13 7.19-.14.75-.42 1-.68 1.03-.58.05-1.02-.38-1.58-.75-.88-.58-1.38-.94-2.23-1.5-.99-.65-.35-1.01.22-1.59.15-.15 2.71-2.48 2.76-2.69.01-.03.01-.14-.07-.19-.08-.05-.19-.02-.27 0-.12.03-1.98 1.25-5.58 3.68-.53.36-1.01.54-1.44.53-.47-.01-1.38-.27-2.06-.49-.83-.27-1.49-.41-1.43-.87.03-.23.36-.48.97-.75 3.79-1.65 6.32-2.73 7.58-3.26 3.61-1.5 4.36-1.77 4.85-1.78.11 0 .35.03.49.14.12.09.15.22.16.33.01.07.01.16 0 .28z" />
                    </svg>
                    Share Score
                </button>
                <button class="btn-primary" onclick="downloadResponseCard()">Download Response Card</button>
                <button class="btn-orange" onclick="reattemptFullTest()">Re-attempt Test</button>
                <button class="btn-light" onclick="closeAnalysisModal()">Close</button>
            </div>
        </div>
    </div>

    <script>
        const DEFAULT_TEST_TIME = __TOTAL_SECONDS__;
        const testData = __TEST_DATA_JSON__;

        let s = { qs: testData, idx: 0, res: {}, time: DEFAULT_TEST_TIME, timer: null, mode: 'test', showSol: false, isReattempt: false, name: '', examMode: 'test' };
        let warningCount = 0;
        let lastQTime = null;
        const storageKey = 'appx_test_state_' + (document.title.replace(/[^a-zA-Z0-9]/g, '_') || 'default');

        function saveState() {
            if (s.mode === 'review') return;
            const dataToSave = { res: s.res, time: s.time, idx: s.idx, name: s.name, mode: s.mode, examMode: s.examMode };
            localStorage.setItem(storageKey, JSON.stringify(dataToSave));
        }

        function loadState() {
            const saved = localStorage.getItem(storageKey);
            if (saved) {
                try {
                    const parsed = JSON.parse(saved);
                    s.res = parsed.res || {};
                    s.time = parsed.time || DEFAULT_TEST_TIME;
                    s.idx = parsed.idx || 0;
                    s.name = parsed.name || '';
                    s.mode = parsed.mode || 'test';
                    s.examMode = parsed.examMode || 'test';
                    return true;
                } catch (e) { console.error(e); }
            }
            return false;
        }

        function populateInstructions() {
            if (!s.qs || !s.qs.length) return;
            let totalQ = s.qs.length;
            let duration = Math.floor(s.time / 60);
            let pos = (s.qs[0] && (s.qs[0].positive_marks || s.qs[0].correct_score)) ? (s.qs[0].positive_marks || s.qs[0].correct_score) : "2";
            let neg = (s.qs[0] && (s.qs[0].negative_marks || s.qs[0].negative_score)) ? (s.qs[0].negative_marks || s.qs[0].negative_score) : "0.25";

            let html = `
                <table style="width: 100%; border-collapse: collapse; margin-top: 10px; margin-bottom: 20px; font-size: 0.95rem; border: 1px solid #cbd5e1; text-align: center;">
                    <thead style="background: #f1f5f9; font-weight: bold; color: #333;">
                        <tr>
                            <th style="padding: 10px; border: 1px solid #cbd5e1;">Test Duration</th>
                            <th style="padding: 10px; border: 1px solid #cbd5e1;">Total Questions</th>
                            <th style="padding: 10px; border: 1px solid #cbd5e1;">Positive Marks</th>
                            <th style="padding: 10px; border: 1px solid #cbd5e1;">Negative Marks</th>
                        </tr>
                    </thead>
                    <tbody>
                        <tr>
                            <td style="padding: 10px; border: 1px solid #cbd5e1; font-weight: bold;">${duration} Minutes</td>
                            <td style="padding: 10px; border: 1px solid #cbd5e1; font-weight: bold;">${totalQ}</td>
                            <td style="padding: 10px; border: 1px solid #cbd5e1; color: #22c55e; font-weight: bold;">+${pos}</td>
                            <td style="padding: 10px; border: 1px solid #cbd5e1; color: #ef4444; font-weight: bold;">-${neg}</td>
                        </tr>
                    </tbody>
                </table>
            `;
            let el = document.getElementById('dynamic-exam-info');
            if (el) el.innerHTML = html;
        }

        window.onload = () => {
            populateInstructions();
            if (loadState() && s.mode === 'test') {
                if (confirm("You have an incomplete test saved. Do you want to resume it?")) {
                    document.getElementById('student-name').value = s.name;
                    document.getElementById('agree-check').checked = true;
                    const modeRadio = document.querySelector(`input[name="exam-mode"][value="${s.examMode}"]`);
                    if (modeRadio) modeRadio.checked = true;
                    startTest(true);
                }
            }
        };

        document.addEventListener('contextmenu', e => e.preventDefault());
        document.addEventListener('copy', e => { e.preventDefault(); alert("Copying is disabled."); });

        function startTest(isResume = false) {
            const checkBox = document.getElementById('agree-check');
            if (!checkBox.checked) return alert("Please check the box confirming you have read the instructions.");

            const nameInput = document.getElementById('student-name').value.trim();
            if (!nameInput) return alert("Please enter your name before starting the test.");

            s.name = nameInput;
            const modeInput = document.querySelector('input[name="exam-mode"]:checked');
            if (modeInput) s.examMode = modeInput.value;

            document.getElementById('instruction-screen').classList.add('hidden');
            document.getElementById('app-container').classList.remove('hidden');
            document.getElementById('app-container').classList.add('flex');

            if (window.innerWidth <= 768) {
                document.getElementById('mobile-close-btn').style.display = 'block';
            }

            initData(isResume);
        }

        function initData(isResume = false) {
            if (!isResume) {
                s.qs.forEach((_, i) => s.res[i] = { opt: null, stat: 'notvis', reopt: null, timeSpent: 0 });
                s.time = DEFAULT_TEST_TIME;
                s.idx = 0;
            } else {
                s.qs.forEach((_, i) => {
                    if (!s.res[i]) s.res[i] = { opt: null, stat: 'notvis', reopt: null, timeSpent: 0 };
                    else if (s.res[i].timeSpent === undefined) s.res[i].timeSpent = 0;
                });
            }

            document.getElementById('u-name').innerText = s.name;
            document.getElementById('u-avatar').innerText = s.name.charAt(0).toUpperCase();

            const firstQ = s.qs[0] || {};
            const sectionName = firstQ.subject || firstQ.topic || '';
            const secTab = document.getElementById('sec-name');
            if (sectionName.trim()) {
                secTab.innerText = sectionName;
                secTab.style.display = 'block';
            } else {
                secTab.style.display = 'none';
            }

            initSections();
            buildPalette(); startClock(); loadQ(s.idx);

            if (s.examMode === 'quiz') {
                document.querySelector('.sidebar').classList.add('hidden');
                document.getElementById('timer-ui').classList.add('hidden');
                document.getElementById('test-actions').classList.add('hidden');
                document.querySelector('.section-bar').classList.add('hidden');
                document.getElementById('quiz-header').classList.remove('hidden');
                document.getElementById('quiz-actions').classList.remove('hidden');
                buildQuizPalette();
                syncQuizPalette(s.idx);
            } else {
                document.querySelector('.sidebar').classList.remove('hidden');
                document.getElementById('timer-ui').classList.remove('hidden');
                document.getElementById('test-actions').classList.remove('hidden');
                document.querySelector('.section-bar').classList.remove('hidden');
                document.getElementById('quiz-header').classList.add('hidden');
                document.getElementById('quiz-actions').classList.add('hidden');
            }
        }

        function buildQuizPalette() {
            const grid = document.getElementById('quiz-palette'); grid.innerHTML = '';
            s.qs.forEach((_, i) => {
                const btn = document.createElement('button');
                btn.className = 'quiz-pal-btn';
                btn.style = 'padding: 6px 12px; min-width: 35px; border: 1px solid var(--border-light); background: white; border-radius: 4px; cursor: pointer; flex-shrink: 0;';
                btn.innerText = i + 1;
                btn.onclick = () => loadQ(i);
                btn.id = `qpal-${i}`;
                grid.appendChild(btn);
            });
        }

        let sectionStarts = {};
        let sectionOrder = [];

        function initSections() {
            sectionStarts = {};
            sectionOrder = [];
            s.qs.forEach((q, i) => {
                const sId = q.section_id || "Other";
                if (sectionStarts[sId] === undefined) {
                    sectionStarts[sId] = i;
                    sectionOrder.push(sId);
                }
            });
            const tabsContainer = document.getElementById('section-tabs');
            tabsContainer.innerHTML = '';
            if (sectionOrder.length > 1) {
                tabsContainer.style.display = 'flex';
                let secCounter = 1;
                sectionOrder.forEach(sId => {
                    let q = s.qs[sectionStarts[sId]];
                    let sName = q.subject || q.section_name || `Section ${secCounter++}`;
                    const btn = document.createElement('button');
                    btn.className = `btn-sec-tab`;
                    btn.id = `tab-${sId}`;
                    btn.innerText = sName;
                    btn.onclick = () => loadQ(sectionStarts[sId]);
                    tabsContainer.appendChild(btn);
                });
            } else {
                tabsContainer.style.display = 'none';
            }
        }

        function toggleMobilePalette() {
            const sidebar = document.querySelector('.sidebar');
            const overlay = document.getElementById('mobile-overlay');
            sidebar.classList.toggle('show-mobile');
            overlay.classList.toggle('show-mobile');
        }

        function reattemptFullTest() {
            if (!confirm("Are you sure you want to re-take this test? Your previous state will be cleared.")) return;
            localStorage.removeItem(storageKey);
            closeAnalysisModal(); warningCount = 0; s.mode = 'test'; s.time = DEFAULT_TEST_TIME;
            s.qs.forEach((_, i) => s.res[i] = { opt: null, stat: 'notvis', reopt: null, timeSpent: 0 });

            document.getElementById('hdr-actions-review').classList.add('hidden');
            document.getElementById('hdr-actions-review').classList.remove('flex');
            document.getElementById('review-nav-bar').classList.add('hidden');
            document.getElementById('review-nav-bar').classList.remove('flex');

            if (s.examMode === 'quiz') {
                document.getElementById('quiz-actions').classList.remove('hidden');
                document.getElementById('sol-box').classList.add('hidden');
                document.getElementById('btn-solution').classList.add('hidden');
            } else {
                document.getElementById('test-actions').classList.remove('hidden');
                document.getElementById('sidebar-foot').classList.remove('hidden');
                document.getElementById('test-legend').classList.remove('hidden');
                document.getElementById('hdr-actions-test').classList.remove('hidden');
                document.getElementById('sol-box').classList.add('hidden');
                document.getElementById('btn-solution').classList.add('hidden');
            }

            startClock(); loadQ(0);
        }

        function buildPalette() {
            const grid = document.getElementById('palette'); grid.innerHTML = '';
            s.qs.forEach((_, i) => {
                const btn = document.createElement('button');
                btn.className = 'shape pal-btn s-notvis'; btn.innerText = i + 1;
                btn.onclick = () => {
                    loadQ(i);
                    if (window.innerWidth <= 768) {
                        toggleMobilePalette();
                    }
                };
                btn.id = `pal-${i}`; grid.appendChild(btn);
            });
        }

        function loadQ(index) {
            if (lastQTime !== null && s.mode === 'test') {
                const timeSpent = Math.floor((Date.now() - lastQTime) / 1000);
                if (s.res[s.idx] && s.res[s.idx].timeSpent !== undefined) {
                    if (!(s.examMode === 'quiz' && s.res[s.idx].opt !== null)) {
                        s.res[s.idx].timeSpent += timeSpent;
                    }
                }
            }
            if (s.mode === 'review' && s.isReattempt && s.idx !== index) {
                s.showSol = false;
            }
            s.idx = index;
            lastQTime = Date.now();
            if (s.mode === 'test') saveState();

            if (s.mode === 'test' && s.res[index].stat === 'notvis') s.res[index].stat = 'notans';

            const q = s.qs[index];

            document.getElementById('q-no').innerText = s.examMode === 'quiz' ? `Question No: ${index + 1}` : `No. ${index + 1}`;

            const currentSectionId = q.section_id || "Other";
            document.querySelectorAll('.btn-sec-tab').forEach(btn => btn.classList.remove('active'));
            const activeTab = document.getElementById(`tab-${currentSectionId}`);
            if (activeTab) activeTab.classList.add('active');

            const qTimeDisplay = document.getElementById('q-time-display');
            qTimeDisplay.style.display = 'block';
            let initialQTime = s.res[index].timeSpent || 0;
            const initialM = Math.floor(initialQTime / 60);
            const initialSec = initialQTime % 60;
            qTimeDisplay.innerText = `⏱ ${String(initialM).padStart(2, '0')}:${String(initialSec).padStart(2, '0')}`;

            document.getElementById('q-text').innerHTML = q.question || '';
            document.getElementById('display-pos-mark').innerText = '+' + (q.positive_marks || q.correct_score || '2');
            document.getElementById('display-neg-mark').innerText = '-' + (q.negative_marks || q.negative_score || '0.5');

            const optsCon = document.getElementById('opt-container'); optsCon.innerHTML = '';
            let cIdx = q.answer ? parseInt(q.answer) - 1 : 0;

            let optionsCount = 0;
            for (let i = 1; i <= 10; i++) {
                if (q[`option_${i}`] || q[`option_image_${i}`]) optionsCount++;
            }

            for (let i = 1; i <= optionsCount; i++) {
                let oIdx = i - 1;
                const txt = q[`option_${i}`] || '';
                const img = q[`option_image_${i}`] ? `<img src="${q[`option_image_${i}`]}">` : '';

                const div = document.createElement('div');
                let isOrigOpt = (s.res[index].opt === oIdx);
                let isReopt = (s.res[index].reopt === oIdx);

                div.className = 'opt-row';
                if (s.mode === 'test' && s.examMode !== 'quiz') {
                    if (isOrigOpt) div.classList.add('selected');
                    div.onclick = () => selOpt(oIdx);
                } else if (s.mode === 'test' && s.examMode === 'quiz') {
                    if (s.res[index].opt !== null) {
                        if (oIdx === cIdx) div.classList.add('is-correct');
                        if (isOrigOpt && oIdx !== cIdx) div.classList.add('is-wrong');
                        div.style.cursor = 'default';
                    } else {
                        div.onclick = () => selOptQuiz(oIdx);
                    }
                } else {
                    if (s.isReattempt) {
                        div.onclick = () => { s.res[s.idx].reopt = oIdx; s.showSol = true; loadQ(s.idx); };
                        if (isReopt || (s.showSol && oIdx === cIdx)) {
                            if (oIdx === cIdx) div.classList.add('is-correct'); else if (isReopt) div.classList.add('is-wrong');
                        }
                    } else {
                        div.classList.add('disabled');
                        if (oIdx === cIdx) div.classList.add('is-correct');
                        if (isOrigOpt && oIdx !== cIdx) div.classList.add('is-wrong');
                    }
                }

                const rad = document.createElement('input'); rad.type = 'radio';
                rad.checked = s.mode === 'test' ? isOrigOpt : (s.isReattempt ? isReopt : isOrigOpt);
                if ((s.mode !== 'test' && !s.isReattempt) || (s.mode === 'test' && s.examMode === 'quiz' && s.res[index].opt !== null)) rad.disabled = true;

                const cDiv = document.createElement('div');
                cDiv.innerHTML = `<div>${String.fromCharCode(65 + oIdx)}. ${txt} ${img}</div>` + (s.mode === 'review' && s.isReattempt && isOrigOpt ? `<span class="badge-original">[Original Answer]</span>` : '');

                div.appendChild(rad); div.appendChild(cDiv);

                if (s.mode === 'test' && s.examMode === 'quiz' && s.res[index].opt !== null) {
                    if (oIdx === cIdx) {
                        const badge = document.createElement('div');
                        badge.className = 'opt-badge correct';
                        badge.innerText = 'Correct ✔';
                        div.appendChild(badge);
                    } else if (isOrigOpt && oIdx !== cIdx) {
                        const badge = document.createElement('div');
                        badge.className = 'opt-badge wrong';
                        badge.innerText = 'Incorrect ✖';
                        div.appendChild(badge);
                    }
                }

                if (s.mode === 'review') {
                    if (oIdx === cIdx) {
                        const badge = document.createElement('div');
                        badge.className = 'opt-badge correct';
                        badge.innerText = 'Correct ✔';
                        div.appendChild(badge);
                    } else if (isOrigOpt && oIdx !== cIdx) {
                        const badge = document.createElement('div');
                        badge.className = 'opt-badge wrong';
                        badge.innerText = 'Incorrect ✖';
                        div.appendChild(badge);
                    }
                }

                optsCon.appendChild(div);
            }

            if (s.mode === 'review' || (s.mode === 'test' && s.examMode === 'quiz' && s.res[index].opt !== null)) {
                const solBox = document.getElementById('sol-box');
                if (s.mode === 'review') {
                    document.getElementById('btn-solution').classList.remove('hidden');
                    document.getElementById('btn-solution').innerText = s.showSol ? "Hide Solution" : "View Solution";
                } else {
                    document.getElementById('btn-solution').classList.add('hidden');
                }

                let solHtml = q.solution_text || '';
                if (q.solution_image_1) solHtml += `<br><img src="${q.solution_image_1}">`;
                if (q.solution_image_2) solHtml += `<br><img src="${q.solution_image_2}">`;

                const tempDiv = document.createElement('div');
                tempDiv.innerHTML = solHtml;
                const textContent = tempDiv.textContent.trim();
                const hasImages = solHtml.includes('<img');

                if (!textContent && !hasImages) {
                    solHtml = "No detailed solution provided.";
                }

                solBox.innerHTML = `<div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px; flex-wrap:wrap; gap:8px;"><strong style="color:#3b82f6;">💡 Solution</strong><a href="https://t.me/Spartans_Prep" target="_blank" style="background:#229ed9; color:white; text-decoration:none; padding:4px 10px; border-radius:4px; font-size:0.8rem; display:flex; align-items:center; gap:5px; font-weight:bold;"><svg viewBox="0 0 24 24" width="12" height="12" style="fill:currentColor;"><path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm4.64 6.8c-.15 1.58-.8 5.42-1.13 7.19-.14.75-.42 1-.68 1.03-.58.05-1.02-.38-1.58-.75-.88-.58-1.38-.94-2.23-1.5-.99-.65-.35-1.01.22-1.59.15-.15 2.71-2.48 2.76-2.69.01-.03.01-.14-.07-.19-.08-.05-.19-.02-.27 0-.12.03-1.98 1.25-5.58 3.68-.53.36-1.01.54-1.44.53-.47-.01-1.38-.27-2.06-.49-.83-.27-1.49-.41-1.43-.87.03-.23.36-.48.97-.75 3.79-1.65 6.32-2.73 7.58-3.26 3.61-1.5 4.36-1.77 4.85-1.78.11 0 .35.03.49.14.12.09.15.22.16.33.01.07.01.16 0 .28z"/></svg>💬 Ask Doubt / Discuss</a></div>${solHtml}`;
                if (s.mode === 'review') {
                    s.showSol ? solBox.classList.remove('hidden') : solBox.classList.add('hidden');
                } else {
                    solBox.classList.remove('hidden');
                }
            } else {
                document.getElementById('sol-box').classList.add('hidden');
                document.getElementById('btn-solution').classList.add('hidden');
            }
            syncPalette();
            syncQuizPalette(index);
            if (window.MathJax && MathJax.typesetPromise) MathJax.typesetPromise();
        }

        function selOpt(idx) { if (s.mode === 'review') return; s.res[s.idx].opt = idx; s.res[s.idx].stat = (s.res[s.idx].stat === 'mark' || s.res[s.idx].stat === 'ansmark') ? 'ansmark' : 'ans'; loadQ(s.idx); }
        function selOptQuiz(idx) {
            if (lastQTime !== null && s.mode === 'test') {
                const timeSpent = Math.floor((Date.now() - lastQTime) / 1000);
                if (s.res[s.idx] && s.res[s.idx].timeSpent !== undefined) {
                    s.res[s.idx].timeSpent += timeSpent;
                }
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
            if (s.idx < s.qs.length - 1) loadQ(s.idx + 1);
        }
        function prevQ() { if (s.idx > 0) loadQ(s.idx - 1); }

        function syncPalette() {
            let c = { ans: 0, mark: 0, notvis: 0, ansmark: 0, notans: 0 };
            s.qs.forEach((_, i) => {
                const btn = document.getElementById(`pal-${i}`); if (!btn) return;
                const stat = s.res[i].stat;

                btn.className = 'shape pal-btn';

                if (s.mode === 'test') {
                    btn.classList.add(`s-${stat}`);
                    if (i === s.idx) btn.classList.add('active-q');
                    c[stat]++;
                } else {
                    const q = s.qs[i];
                    const cIdx = q.answer ? parseInt(q.answer) - 1 : 0;
                    const opt = s.res[i].opt;

                    if (opt === null) {
                        btn.classList.add('s-unatt-review');
                    } else if (opt === cIdx) {
                        btn.classList.add('s-correct-review');
                    } else {
                        btn.classList.add('s-wrong-review');
                    }
                    if (i === s.idx) btn.classList.add('active-q');
                }
            });
            if (s.mode === 'test') {
                document.getElementById('c-ans').innerText = c.ans;
                document.getElementById('c-mark').innerText = c.mark;
                document.getElementById('c-notvis').innerText = c.notvis;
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

                if (s.mode === 'review') {
                    let opt = s.res[i].opt;
                    let cIdx = q.answer ? parseInt(q.answer) - 1 : 0;
                    if (opt !== null) {
                        if (opt === cIdx) btn.classList.add('correct');
                        else btn.classList.add('wrong');
                    }
                } else if (s.mode === 'test' && s.res[i].opt !== null) {
                    let opt = s.res[i].opt;
                    let cIdx = q.answer ? parseInt(q.answer) - 1 : 0;
                    if (opt === cIdx) btn.classList.add('correct');
                    else btn.classList.add('wrong');
                }

                if (i === index) btn.classList.add('active');
            });

            const btnNext = document.getElementById('btn-q-next');
            if (s.mode === 'test' && s.res[index].opt !== null) {
                btnNext.innerText = 'Next >';
            } else {
                btnNext.innerText = 'Skip >';
            }

            if (s.mode === 'review') {
                btnNext.innerText = 'Next >';
                document.getElementById('btn-q-submit').classList.add('hidden');
            } else {
                document.getElementById('btn-q-submit').classList.remove('hidden');
            }

            const palBtn = document.getElementById(`qpal-${index}`);
            if (palBtn) {
                palBtn.scrollIntoView({ behavior: 'smooth', inline: 'center', block: 'nearest' });
            }
        }

        function toggleSolution() { s.showSol = !s.showSol; loadQ(s.idx); }
        function toggleReattempt() { s.isReattempt = document.getElementById('reattempt-toggle').checked; loadQ(s.idx); }
        function toggleFullscreen() { !document.fullscreenElement ? document.documentElement.requestFullscreen() : document.exitFullscreen(); }

        function startClock() {
            clearInterval(s.timer);
            s.timer = setInterval(() => {
                if (s.time <= 0) { clearInterval(s.timer); submitExam(); return; }
                s.time--;
                let h = Math.floor(s.time / 3600).toString().padStart(2, '0');
                let m = Math.floor((s.time % 3600) / 60).toString().padStart(2, '0');
                let sec = Math.floor(s.time % 60).toString().padStart(2, '0');
                document.getElementById('t-h1').innerText = h[0]; document.getElementById('t-h2').innerText = h[1];
                document.getElementById('t-m1').innerText = m[0]; document.getElementById('t-m2').innerText = m[1];
                document.getElementById('t-s1').innerText = sec[0]; document.getElementById('t-s2').innerText = sec[1];

                if (s.mode === 'test' && lastQTime !== null) {
                    let currentSpent = Math.floor((Date.now() - lastQTime) / 1000);
                    if (s.examMode === 'quiz' && s.res[s.idx].opt !== null) {
                        currentSpent = 0;
                    }
                    const totalSpentForQ = (s.res[s.idx].timeSpent || 0) + currentSpent;
                    const qm = Math.floor(totalSpentForQ / 60);
                    const qsec = totalSpentForQ % 60;
                    const qTimeDisplay = document.getElementById('q-time-display');
                    if (qTimeDisplay) {
                        qTimeDisplay.innerText = `⏱ ${String(qm).padStart(2, '0')}:${String(qsec).padStart(2, '0')}`;
                    }
                }
            }, 1000);
        }

        function openSubmitModal() {
            if (window.innerWidth <= 768) {
                const sidebar = document.querySelector('.sidebar');
                if (sidebar.classList.contains('show-mobile')) {
                    toggleMobilePalette();
                }
            }
            let a = 0, na = 0; s.qs.forEach((_, i) => s.res[i].opt !== null ? a++ : na++);
            document.getElementById('m-tot').innerText = s.qs.length; document.getElementById('m-ans').innerText = a; document.getElementById('m-notans').innerText = na;
            document.getElementById('submit-modal').classList.remove('hidden');
        }
        function closeSubmitModal() { document.getElementById('submit-modal').classList.add('hidden'); }
        function openAnalysisModal() { document.getElementById('analysis-modal').classList.remove('hidden'); }
        function closeAnalysisModal() { document.getElementById('analysis-modal').classList.add('hidden'); }
        function shareOnTelegram() {
            downloadResponseCard();

            const score = document.getElementById('a-score').innerText;
            const attempted = document.getElementById('a-attempted').innerText;
            const correct = document.getElementById('a-corr').innerText;
            const wrong = document.getElementById('a-wrong').innerText;
            const testTitle = document.getElementById('test-title').innerText || 'Quiz';

            const message = `🏆 *My Performance Analysis*\\n\\n📝 *Test:* ${testTitle}\\n🎯 *Score:* ${score}\\n✅ *Attempted:* ${attempted}\\n✔️ *Correct:* ${correct}\\n❌ *Wrong:* ${wrong}\\n\\n📂 *(My detailed Response Sheet HTML has been downloaded to my device)*\\n\\nCan you beat my score? Join *Spartans - Daily Challenge & Discussion* group to practice and solve doubts! 🚀\\n\\n👉 *Join Group:* https://t.me/Spartans_Prep`;

            const shareUrl = `https://t.me/share/url?url=https://t.me/Spartans_Prep&text=${encodeURIComponent(message)}`;
            window.open(shareUrl, '_blank');
        }

        function submitExam() {
            if (lastQTime !== null && s.mode === 'test') {
                const timeSpent = Math.floor((Date.now() - lastQTime) / 1000);
                if (s.res[s.idx]) {
                    if (s.res[s.idx].timeSpent === undefined) s.res[s.idx].timeSpent = 0;
                    s.res[s.idx].timeSpent += timeSpent;
                }
            }
            closeSubmitModal(); clearInterval(s.timer);
            localStorage.removeItem(storageKey);
            let c = 0, w = 0, att = 0;
            let totalScore = 0;

            s.qs.forEach((q, i) => {
                let opt = s.res[i].opt;
                let cIdx = q.answer ? parseInt(q.answer) - 1 : 0;
                let posMarks = parseFloat(q.positive_marks || q.correct_score || 2);
                let negMarks = parseFloat(q.negative_marks || q.negative_score || 0.5);

                if (opt !== null) {
                    att++;
                    if (opt === cIdx) {
                        c++;
                        totalScore += posMarks;
                    } else {
                        w++;
                        totalScore -= negMarks;
                    }
                }
            });

            document.getElementById('a-score').innerText = totalScore.toFixed(2);
            document.getElementById('a-attempted').innerText = att;
            document.getElementById('a-corr').innerText = c;
            document.getElementById('a-wrong').innerText = w;

            s.mode = 'review';
            document.getElementById('test-actions').classList.add('hidden');
            document.getElementById('sidebar-foot').classList.add('hidden');
            document.getElementById('test-legend').classList.add('hidden');
            document.getElementById('hdr-actions-test').classList.add('hidden');

            if (s.examMode !== 'quiz') {
                document.getElementById('hdr-actions-review').classList.remove('hidden');
                document.getElementById('hdr-actions-review').classList.add('flex');
                document.getElementById('review-nav-bar').classList.remove('hidden');
                document.getElementById('review-nav-bar').classList.add('flex');
                document.getElementById('btn-detailed-solution').style.display = 'none';
            } else {
                document.getElementById('quiz-actions').classList.add('hidden');
                document.getElementById('btn-detailed-solution').style.display = 'inline-block';
            }

            loadQ(0); openAnalysisModal();
        }

        function downloadResponseCard() {
            let htmlContent = `
            <!DOCTYPE html>
            <html>
            <head>
                <title>Response Card - ${s.name}</title>
                <style>
                    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; background: #f8fafc; color: #334155; padding: 20px; line-height: 1.6; }
                    .header { text-align: center; margin-bottom: 20px; }
                    .summary { display: flex; justify-content: space-around; background: white; padding: 20px; border-radius: 8px; margin-bottom: 30px; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }
                    .summary div { text-align: center; }
                    .summary span { display: block; font-size: 24px; font-weight: bold; }
                    .q-container { background: white; padding: 20px; border-radius: 8px; margin-bottom: 20px; box-shadow: 0 1px 3px rgba(0,0,0,0.1); page-break-inside: avoid; }
                    .q-header { display: flex; justify-content: space-between; border-bottom: 1px solid #e2e8f0; padding-bottom: 10px; margin-bottom: 15px; font-weight: bold; color: #475569; }
                    .q-text { font-size: 1.05rem; margin-bottom: 15px; }
                    .q-text img, .opt-row img, .solution-box img { max-width: 100%; height: auto; }
                    .opt-row { display: flex; align-items: flex-start; padding: 12px 15px; margin-bottom: 10px; border: 1px solid #e2e8f0; border-radius: 6px; }
                    .opt-row.is-correct { border-color: #22c55e; background: #f0fdf4; }
                    .opt-row.is-wrong { border-color: #ef4444; background: #fef2f2; }
                    .opt-label { margin-right: 15px; font-weight: bold; }
                    .solution-box { margin-top: 15px; padding: 15px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; }
                    .badge { font-size: 0.8rem; padding: 2px 6px; border-radius: 4px; margin-left: 10px; }
                    .badge.correct { background: #22c55e; color: white; }
                    .badge.wrong { background: #ef4444; color: white; }
                    .badge.unattempted { background: #64748b; color: white; }
                </style>
            </head>
            <body>
                <div class="header">
                    <h1>Mock Test Response Card</h1>
                    <h2>Student: ${s.name}</h2>
                </div>
                <div class="summary">
                    <div><span style="color:#3b82f6;">${document.getElementById('a-score').innerText}</span>Score</div>
                    <div><span style="color:#1e293b;">${document.getElementById('a-attempted').innerText}</span>Attempted</div>
                    <div><span style="color:#22c55e;">${document.getElementById('a-corr').innerText}</span>Correct</div>
                    <div><span style="color:#ef4444;">${document.getElementById('a-wrong').innerText}</span>Wrong</div>
                </div>
            `;

            const sections = {};
            let secCounter = 1;
            s.qs.forEach((q, i) => {
                const sId = q.section_id || "Other";
                if (!sections[sId]) {
                    sections[sId] = {
                        name: q.subject || q.section_name || `Section ${secCounter++}`,
                        qs: []
                    };
                }
                sections[sId].qs.push({ q, i });
            });

            for (const [sId, group] of Object.entries(sections)) {
                htmlContent += `<h2 style="background:#e2e8f0; padding:12px; margin-top:40px; margin-bottom:20px; border-radius:6px; color:#1e293b; text-align:center;">${group.name}</h2>`;

                group.qs.forEach(({ q, i }) => {
                    let opt = s.res[i].opt;
                    let cIdx = q.answer ? parseInt(q.answer) - 1 : 0;

                    let statBadge = '<span class="badge unattempted">Unattempted</span>';
                    if (opt !== null) {
                        statBadge = (opt === cIdx) ? '<span class="badge correct">Correct</span>' : '<span class="badge wrong">Wrong</span>';
                    }

                    let timeStr = "";
                    if (s.res[i].timeSpent !== undefined) {
                        const m = Math.floor(s.res[i].timeSpent / 60);
                        const sec = s.res[i].timeSpent % 60;
                        timeStr = `⏱ ${String(m).padStart(2, '0')}:${String(sec).padStart(2, '0')}`;
                    }

                    htmlContent += `
                    <div class="q-container">
                        <div class="q-header">
                            <div>No. ${i + 1} ${statBadge}</div>
                            <div>${timeStr}</div>
                        </div>
                        <div class="q-text">${q.question || ''}</div>
                    `;

                    let optionsCount = 0;
                    for (let j = 1; j <= 10; j++) {
                        if (q[`option_${j}`] || q[`option_image_${j}`]) optionsCount++;
                    }

                    for (let j = 1; j <= optionsCount; j++) {
                        let oIdx = j - 1;
                        const txt = q[`option_${j}`] || '';
                        const img = q[`option_image_${j}`] ? `<br><img src="${q[`option_image_${j}`]}">` : '';

                        let optClass = '';
                        let marker = '';
                        if (oIdx === cIdx) {
                            optClass = 'is-correct';
                        }
                        if (opt === oIdx && opt !== cIdx) {
                            optClass = 'is-wrong';
                            marker = ' <strong style="color:#ef4444;">[Your Answer]</strong>';
                        }
                        if (opt === oIdx && opt === cIdx) {
                            marker = ' <strong style="color:#22c55e;">[Your Answer]</strong>';
                        }

                        htmlContent += `
                        <div class="opt-row ${optClass}">
                            <div class="opt-label">${String.fromCharCode(65 + oIdx)}.</div>
                            <div>${txt} ${img} ${marker}</div>
                        </div>`;
                    }

                    let solHtml = q.solution_text || '';
                    if (q.solution_image_1) solHtml += `<br><img src="${q.solution_image_1}">`;
                    if (q.solution_image_2) solHtml += `<br><img src="${q.solution_image_2}">`;

                    if (!solHtml.trim()) solHtml = "No detailed solution provided.";

                    htmlContent += `
                        <div class="solution-box">
                            <strong>Solution:</strong><br><br>${solHtml}
                        </div>
                    </div>`;
                });
            }

            htmlContent += `
                <script>
                    window.onload = function() { window.print(); }
                <\\/script>
            </body>
            </html>`;

            const blob = new Blob([htmlContent], { type: 'text/html' });
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = `Response_Card_${s.name.replace(/\\s+/g, '_')}.html`;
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
