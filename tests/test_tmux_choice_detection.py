import pytest

from sessions.session_run_service import SessionRunService, _is_claude_selected_answer_review


def test_working_status_is_not_a_choice_question() -> None:
    # Индикатор работы codex приходил каждую секунду и распознавался как вопрос,
    # из-за чего в чат сыпались новые сообщения.
    text = "• Working (12s • esc to interrupt)\n\n› Write tests for @filename"

    assert SessionRunService._is_cli_choice_question(text) is False


def test_footer_hint_is_not_a_choice_question() -> None:
    assert SessionRunService._is_cli_choice_question("bypass permissions on (shift+tab to cycle)") is False


def test_real_choice_question_is_still_detected() -> None:
    text = "Do you trust the files in this folder?\n  1. Yes, proceed\n  2. No, exit\nEnter selection [1-2]:"

    assert SessionRunService._is_cli_choice_question(text) is True


def test_numbered_options_are_parsed() -> None:
    text = "Выберите вариант:\n1. Первый\n2) Второй"

    question, options = SessionRunService._parse_cli_choice_question(text)

    assert question == "Выберите вариант:"
    assert options == ["1. Первый", "2. Второй"]


def test_unrecognized_options_do_not_produce_placeholders() -> None:
    question, options = SessionRunService._parse_cli_choice_question("Enter selection [1-2]:")

    assert options == []
    assert "Option 1" not in question


def test_command_output_with_timestamps_is_not_a_choice_question() -> None:
    # Экран codex с выводом `find -printf '%T@ %p\n'`: строки начинаются с числа и
    # точки, и старая эвристика делала из них меню с кнопками.
    text = (
        "• Ran ps -eo pid,ppid,etimes,cmd | rg 'pytest' | tail -n 8; find /tmp -name 'host_bwrap'?\n"
        "  1754161234.5678900 /tmp/pytest-of-root/pytest-242/host_bwrap\n"
        "  1754161200.1234500 /tmp/pytest-of-root/pytest-241/host_bwrap\n"
        "  1754161100.7654300 /tmp/pytest-of-root/pytest-240/host_bwrap\n"
        "+122 lines (ctrl + t to view transcript)"
    )

    assert SessionRunService._is_cli_choice_question(text) is False
    assert SessionRunService._parse_cli_choice_question(text)[1] == []


def test_agent_numbered_list_without_menu_cursor_is_not_a_choice_question() -> None:
    # Агент печатает нумерованные списки в обычном ответе — это не меню TUI.
    text = "Что делать дальше?\n1. Починить тест\n2. Удалить кейс"

    assert SessionRunService._is_cli_choice_question(text) is False


def test_quoted_numbered_questions_are_not_a_menu() -> None:
    text = (
        "Пример упражнения:\n"
        "> 1. Какие варианты вы рассматриваете?\n"
        "> 2. Что для вас важнее всего?\n"
        "> 3. Какой шаг поможет проверить вариант?"
    )

    assert SessionRunService._is_cli_choice_question(text) is False
    assert SessionRunService._parse_cli_choice_question(text)[1] == []


def test_options_do_not_merge_across_separate_lists() -> None:
    text = "План:\n1. Первый пункт\n2. Второй пункт\n\nДругой список:\n3. Третий пункт"

    assert SessionRunService._parse_cli_choice_question(text)[1] == ["1. Первый пункт", "2. Второй пункт"]


def test_menu_after_agent_list_uses_its_own_question_and_options() -> None:
    text = "План:\n1. Проверить\n2. Исправить\n\nПродолжить?\n  1. Да\n❯ 2. Нет\n\n3. Лишний пункт"

    assert SessionRunService._is_cli_choice_question(text) is True
    assert SessionRunService._parse_cli_choice_question(text) == ("Продолжить?", ["1. Да", "2. Нет"])


def test_checkbox_in_prose_does_not_turn_a_numbered_list_into_a_menu() -> None:
    text = "Символ ☐ означает флажок.\n\nПлан:\n1. Проверить\n2. Исправить"

    assert SessionRunService._is_cli_choice_question(text) is False


def test_numbered_checkbox_menu_is_detected() -> None:
    text = "Выберите варианты:\n☐ 1. Первый\n☐ 2. Второй"

    assert SessionRunService._is_cli_choice_question(text) is True
    assert SessionRunService._parse_cli_choice_question(text) == (
        "Выберите варианты:", ["1. Первый", "2. Второй"],
    )


def test_tui_menu_with_cursor_is_detected() -> None:
    text = "Do you want to proceed?\n❯ 1. Yes\n  2. No, tell Claude what to do differently"

    assert SessionRunService._is_cli_choice_question(text) is True
    question, options = SessionRunService._parse_cli_choice_question(text)
    assert question == "Do you want to proceed?"
    assert options == ["1. Yes", "2. No, tell Claude what to do differently"]


def test_question_keeps_only_lines_next_to_options() -> None:
    # Раньше вопросом становился весь буфер экрана над первым вариантом.
    noise = "\n".join(f"log line {i}" for i in range(40))
    text = f"{noise}\n\nВыберите вариант:\n❯ 1. Первый\n  2. Второй"

    question, options = SessionRunService._parse_cli_choice_question(text)

    assert question == "Выберите вариант:"
    assert options == ["1. Первый", "2. Второй"]


def test_question_without_blank_separator_is_capped() -> None:
    noise = "\n".join(f"log line {i}" for i in range(40))
    text = f"{noise}\nВыберите вариант:\n❯ 1. Первый\n  2. Второй"

    question, _ = SessionRunService._parse_cli_choice_question(text)

    assert question.splitlines()[-1] == "Выберите вариант:"
    assert len(question.splitlines()) <= 12


def test_out_of_order_numbers_are_not_options() -> None:
    text = "Отчёт:\n3. третий пункт\n7. седьмой пункт"

    assert SessionRunService._parse_cli_choice_question(text)[1] == []


def _claude_permission_frame(timer: str, command: str) -> str:
    # Кадр без пустой строки над меню: так Claude рисует разрешение на команду.
    return (
        "… +22 lines (ctrl+o to expand)\n"
        "tool: Bash (cd /work && ls)\n"
        "ok tests\n"
        f"Running…  ({timer} · timeout 10m)\n"
        "(ctrl+b ctrl+b (twice) to run in background)\n"
        "Permission Required: Bash command · from the general-purpose agent\n"
        "> Run shell command\n"
        f"> {command}\n"
        "Do you want to proceed?\n"
        "❯ 1. Yes\n"
        "  2. No\n"
    )


def test_ticking_permission_timer_does_not_change_question_or_id() -> None:
    early = _claude_permission_frame("5s", "rm -f Tests/LacEditorTests/*")
    later = _claude_permission_frame("1m 27s", "rm -f Tests/LacEditorTests/*")

    early_question, early_options = SessionRunService._parse_cli_choice_question(early)
    later_question, later_options = SessionRunService._parse_cli_choice_question(later)

    assert early_options == ["1. Yes", "2. No"]
    assert later_options == early_options
    assert "timeout" not in early_question
    assert "rm -f Tests/LacEditorTests/*" in early_question
    assert early_question == later_question
    assert SessionRunService._tmux_choice_question_id("s45", early_question, early_options) == (
        SessionRunService._tmux_choice_question_id("s45", later_question, later_options)
    )


def test_different_permission_commands_keep_different_question_ids() -> None:
    first_question, first_options = SessionRunService._parse_cli_choice_question(
        _claude_permission_frame("5s", "rm -f Tests/LacEditorTests/*")
    )
    second_question, second_options = SessionRunService._parse_cli_choice_question(
        _claude_permission_frame("6s", "rm -rf /tmp/other")
    )

    assert first_question != second_question
    assert SessionRunService._tmux_choice_question_id("s45", first_question, first_options) != (
        SessionRunService._tmux_choice_question_id("s45", second_question, second_options)
    )


def _claude_ask_user_frame() -> str:
    # Вопрос Claude без курсора: длинный пункт перенесён, внизу подсказка про номер.
    return (
        "tool: Bash (sed -n 1,40p src/store.py)\n"
        "        self.directory = store.generation_dir(project.uid, record.uid)\n"
        "Question: Очистка\n"
        "> Как очистить тестовый проект?\n"
        "> История на 70 МБ, плюс настройки проекта.\n"
        "1. Удалить историю (Рекомендую) — Сохранить input.txt рядом с проектом,\n"
        " удалить папку истории целиком.\n"
        "2. Удалить и ресурсы проекта — То же, плюс фон и заставку.\n"
        "3. Только медиа истории — Удалить media и workspace.\n"
        "4. Other\n"
        "5. Chat about this\n"
        "Select with numbers [1-5]. Then Enter to submit or Escape to cancel:\n"
    )


def _claude_question_list_frame() -> str:
    # Несколько вопросов Claude: заголовок «Questions:», пункт перенесён по краю
    # экрана без отступа. Подсказка «Select with numbers» на этом кадре есть.
    return (
        "claude: Порты 80 и 443 на bots уже заняты Caddy.\n"
        "Questions: Прокси, Публикация, Старый код\n"
        "> Порты 80/443 на bots занимает Caddy. Как организовать удалённый доступ к\n"
        "> video_explainer?\n"
        "1. Angie вместо Caddy (Рекомендую) — Ставлю Angie и переношу маршруты. Будет короткий перерыв ezobot (секунды)\n"
        "при переключении портов; откат — запустить Caddy обратно.\n"
        "2. Оставить Caddy — Angie не ставим, добавляю video_explainer в Caddyfile.\n"
        "3. Angie за Caddy — Caddy остаётся на 80/443 и передаёт домен в Angie.\n"
        "4. Other\n"
        "5. Chat about this\n"
        "Select with numbers [1-5]. Then Enter to submit or Escape to cancel:\n"
    )


def test_claude_question_list_keeps_wrapped_options_and_round_trips() -> None:
    text = _claude_question_list_frame()

    assert SessionRunService._is_cli_choice_question(text) is True
    question, options = SessionRunService._parse_cli_choice_question(text)

    assert question.startswith("Questions: Прокси, Публикация, Старый код")
    assert "Порты 80 и 443 на bots уже заняты" not in question
    assert options[0].startswith("1. Angie вместо Caddy (Рекомендую)")
    assert options[0].endswith("запустить Caddy обратно.")
    assert "при переключении портов" in options[0]
    assert options[1:] == [
        "2. Оставить Caddy — Angie не ставим, добавляю video_explainer в Caddyfile.",
        "3. Angie за Caddy — Caddy остаётся на 80/443 и передаёт домен в Angie.",
        "5. Chat about this",
    ]
    # Монитор отдаёт в превью уже разобранный блок, без подсказки внизу.
    # Строка Other в тексте остаётся, иначе повторный разбор теряет Chat.
    preview = SessionRunService._choice_preview_text(
        question,
        options,
        SessionRunService._claude_other_choice_number(text),
    )
    assert SessionRunService._is_cli_choice_question(preview) is True
    assert SessionRunService._parse_cli_choice_question(preview)[1] == options
    assert "Other" not in "\n".join(SessionRunService._parse_cli_choice_question(preview)[1])


def _claude_answer_confirm_frame(hint: str) -> str:
    # После списка вопросов Claude просит подтвердить ответы: y или n, не цифры.
    return (
        "claude: Ещё одно замечание по третьей вставке.\n"
        "Questions: Исправление (answered), Вставка 3 (answered)\n"
        "Review your answers\n"
        "> В первой видеовставке губы переключились раньше. Что делаем?\n"
        "→ Упростить промпт (Recommended)\n"
        "> Разобрать также ошибку третьей вставки?\n"
        "→ Да, разобрать\n"
        "Ready to submit your answers?\n"
        "y. Submit answers\n"
        "n. Cancel\n"
        f"{hint}"
        "Enter y/n:\n"
    )


@pytest.mark.parametrize("hint", ["", "Answer y or n.\n"])
def test_claude_answer_confirm_is_a_choice_and_round_trips(hint: str) -> None:
    text = _claude_answer_confirm_frame(hint)

    assert SessionRunService._is_cli_choice_question(text) is True
    question, options = SessionRunService._parse_cli_choice_question(text)

    assert question.startswith("Review your answers")
    assert "Ready to submit your answers?" in question
    assert "Упростить промпт" in question
    assert "Ещё одно замечание" not in question
    assert "Answer y or n." not in question
    assert options == ["y. Submit answers", "n. Cancel"]
    preview = "\n".join([question, f"❯ {options[0]}", *options[1:]])
    assert SessionRunService._is_cli_choice_question(preview) is True
    assert SessionRunService._parse_cli_choice_question(preview)[1] == options


def test_answer_confirm_ignores_numbered_list_above() -> None:
    text = (
        "1. Старый пункт из журнала\n"
        "2. Ещё один пункт\n"
        "Review your answers\n"
        "> Оставить изменение?\n"
        "→ Да\n"
        "y. Submit answers\n"
        "n. Cancel\n"
        "Enter y/n:\n"
    )

    assert SessionRunService._is_cli_choice_question(text) is True
    assert SessionRunService._parse_cli_choice_question(text)[1] == ["y. Submit answers", "n. Cancel"]


def test_yes_no_letters_without_confirm_prompt_are_not_a_menu() -> None:
    text = "Заметка:\ny. Submit answers\nn. Cancel"

    assert SessionRunService._is_cli_choice_question(text) is False
    assert SessionRunService._parse_cli_choice_question(text)[1] == []


def test_claude_ask_user_menu_without_cursor_is_a_choice() -> None:
    text = _claude_ask_user_frame()

    assert SessionRunService._is_cli_choice_question(text) is True
    question, options = SessionRunService._parse_cli_choice_question(text)

    assert question.startswith("Question: Очистка")
    assert "store.generation_dir" not in question
    assert options == [
        "1. Удалить историю (Рекомендую) — Сохранить input.txt рядом с проектом, удалить папку истории целиком.",
        "2. Удалить и ресурсы проекта — То же, плюс фон и заставку.",
        "3. Только медиа истории — Удалить media и workspace.",
        "5. Chat about this",
    ]


def test_other_chrome_is_dropped_but_chat_about_this_keeps_its_number() -> None:
    # Четыре настоящих ответа, затем служебные Other и Chat. Лимит — пять
    # кнопок. Other убираем до обрезки, иначе Chat не помещается.
    text = (
        "Question: Иллюстрации\n"
        "1. Без картинок\n"
        "2. Только иллюстрации\n"
        "3. Иллюстрации и Remotion\n"
        "4. Ещё вариант\n"
        "5. Other\n"
        "6. Chat about this\n"
        "Select with numbers [1-6]. Then Enter to submit or Escape to cancel:\n"
    )

    assert SessionRunService._is_cli_choice_question(text) is True
    _question, options = SessionRunService._parse_cli_choice_question(text)

    assert options == [
        "1. Без картинок",
        "2. Только иллюстрации",
        "3. Иллюстрации и Remotion",
        "4. Ещё вариант",
        "6. Chat about this",
    ]
    assert SessionRunService._claude_other_choice_number(text) == "5"


def test_russian_option_is_not_treated_as_other_chrome() -> None:
    text = (
        "Question: Проект\n"
        "❯ 1. Другой проект целиком\n"
        "  2. Кухня\n"
        "  3. Other\n"
        "  4. Chat about this\n"
    )

    _question, options = SessionRunService._parse_cli_choice_question(text)

    assert options == [
        "1. Другой проект целиком",
        "2. Кухня",
        "4. Chat about this",
    ]


def test_question_id_is_stable_for_repeated_frames() -> None:
    first = SessionRunService._tmux_choice_question_id("s5", "Выбор?", ["1. Да", "2. Нет"])
    second = SessionRunService._tmux_choice_question_id("s5", "Выбор?", ["1. Да", "2. Нет"])

    assert first == second


def test_question_id_differs_for_different_questions() -> None:
    first = SessionRunService._tmux_choice_question_id("s5", "Выбор?", ["1. Да"])
    other = SessionRunService._tmux_choice_question_id("s5", "Другой выбор?", ["1. Да"])

    assert first != other


def test_menu_without_cursor_ignores_explanation_list() -> None:
    text = (
        "Почему так вышло:\n1. Планировщик завышает время.\n2. Код дописывает.\n\n"
        "Questions: Нехватка (answered), План\n> Чинить ли планировщик?\n"
        "1. Да\n2. Нет\n3. Other\n4. Chat about this\n"
        "Select with numbers [1-4]. Then Enter to submit or Escape to cancel:"
    )
    assert SessionRunService._is_cli_choice_question(text)
    assert SessionRunService._parse_cli_choice_question(text) == (
        "Questions: Нехватка (answered), План\n> Чинить ли планировщик?",
        ["1. Да", "2. Нет", "4. Chat about this"],
    )


def test_menu_hint_mentioned_in_answer_is_not_a_menu() -> None:
    text = (
        "Причины:\n1. Планировщик завышает время.\n2. Код дописывает.\n\n"
        "Нужно искать меню возле подсказки Select with numbers, сохраняя пояснение."
    )
    assert not SessionRunService._is_cli_choice_question(text)


def test_old_menu_footer_does_not_override_new_cursor_menu() -> None:
    text = (
        "Старый вопрос\n1. Старый ответ\n2. Другой ответ\n3. Other\n"
        "Select with numbers [1-3]. Then Enter to submit:\n\n"
        "Новый вопрос\n❯ 1. Да\n2. Нет"
    )
    assert SessionRunService._parse_cli_choice_question(text) == ("Новый вопрос", ["1. Да", "2. Нет"])
    assert SessionRunService._claude_other_choice_number(text) == ""


def test_menu_example_above_cli_input_prompt_is_not_waiting_for_choice() -> None:
    text = "Пример:\n1. Да\n2. Нет\nSelect with numbers [1-2]. Then Enter to submit:\n\n› Ask Codex to do anything"
    assert not SessionRunService._is_cli_choice_question(text)


def test_bash_permission_with_ctrl_x_hint_first_is_a_choice() -> None:
    # Живой кадр s46: курсора на «1. Yes» нет, подсказка начинается с ctrl+x.
    text = (
        "Permission Required: Bash command\n"
        "> Run shell command\n"
        "> rm $D/${n}_$p.speech.wav\n"
        "> Dangerous rm operation on possibly-empty variable path: $D/${n}_$p.speech.wav\n"
        "⚠ Claude Code will automatically block this request in about 2 minutes, "
        "to avoid holding up an unattended session\n"
        "Do you want to proceed?\n"
        "1. Yes\n"
        "2. No\n"
        "Select with numbers [1-2]. Then Enter to submit or Escape to cancel:\n"
        "ctrl+x r to report unwanted prompt · esc to cancel\n"
    )

    assert SessionRunService._is_cli_choice_question(text) is True
    question, options = SessionRunService._parse_cli_choice_question(text)
    assert options == ["1. Yes", "2. No"]
    assert "Do you want to proceed?" in question
    assert "rm $D/${n}_$p.speech.wav" in question


def test_claude_choice_prompt_with_trailing_esc_hint_line_is_recognized() -> None:
    text = (
        "ode can't follow the directory changes in this command, so it can't tell what that would remove\n"
        "Do you want to proceed?\n"
        "1. Yes\n"
        "2. No\n"
        "Select with numbers [1-2]. Then Enter to submit or Escape to cancel:\n"
        "Esc to cancel · ctrl+x ctrl+k twice to stop background agents · ctrl+x r to report unwanted prompt"
    )
    assert SessionRunService._is_cli_choice_question(text) is True
    assert SessionRunService._parse_cli_choice_question(text) == (
        "ode can't follow the directory changes in this command, so it can't tell what that would remove\n"
        "Do you want to proceed?",
        ["1. Yes", "2. No"],
    )


def _claude_answered_questions_frame() -> str:
    # Claude Code 2.1: после выбора всех пунктов нет «Review your answers» и «→».
    # Внизу остаётся подтверждение y/n и подсказка Esc.
    return (
        "Мой совет: формат «Сравнение вариантов».\n"
        "Questions: Формат (answered), Название (answered)\n"
        "Формат: Сравнение (Recommended)\n"
        "Название: Квадрант Gartner\n"
        "y. Submit answers\n"
        "n. Cancel\n"
        "Enter y/n:\n"
        "esc to cancel\n"
    )


def test_old_review_with_arrow_is_still_auto_confirmed() -> None:
    text = (
        "Questions: Действие (answered)\n"
        "Review your answers\n"
        "> Что сделать?\n"
        "→ Мой ответ\n"
        "y. Submit answers\n"
        "n. Cancel\n"
        "Answer y or n.\n"
        "Enter y/n:\n"
        "Esc to cancel · ctrl+x r to report unwanted prompt\n"
    )

    assert _is_claude_selected_answer_review(text) is True


def test_answered_questions_screen_is_confirmed_automatically() -> None:
    text = _claude_answered_questions_frame()

    assert _is_claude_selected_answer_review(text) is True
    assert SessionRunService._is_cli_choice_question(text) is True
    question, options = SessionRunService._parse_cli_choice_question(text)
    assert "Сравнение (Recommended)" in question
    assert "Квадрант Gartner" in question
    assert options == ["y. Submit answers", "n. Cancel"]


def test_unfinished_questions_screen_is_not_auto_confirmed() -> None:
    text = (
        "Questions: Формат (answered), Название\n"
        "> Какое название дать выпуску?\n"
        "1. Квадрант Gartner\n"
        "2. Управление данными\n"
        "Select with numbers [1-2]. Then Enter to submit or Escape to cancel:\n"
    )

    assert _is_claude_selected_answer_review(text) is False
    assert SessionRunService._is_cli_choice_question(text) is True


def test_review_without_selection_stays_a_button_question() -> None:
    text = (
        "Review your answers\n"
        "Ready to submit your answers?\n"
        "y. Submit answers\n"
        "n. Cancel\n"
        "Enter y/n:\n"
    )

    assert _is_claude_selected_answer_review(text) is False
    assert SessionRunService._is_cli_choice_question(text) is True
    assert SessionRunService._parse_cli_choice_question(text)[1] == ["y. Submit answers", "n. Cancel"]


def test_folder_trust_is_not_an_answer_review() -> None:
    text = (
        "y. Yes, I trust this folder\n"
        "n. No, exit\n"
        "Enter y/n:\n"
        "Enter to confirm · Esc to cancel\n"
    )

    assert _is_claude_selected_answer_review(text) is False
    assert SessionRunService._is_cli_choice_question(text) is False


def test_claude_multi_select_and_confirm_with_trailing_esc_hint_are_recognized() -> None:
    multi = (
        "Choose features\n"
        "1. Alpha\n"
        "2. Beta\n"
        "Select with numbers [1-2] (comma- or space-separated for several). Then Enter to submit or Escape to cancel:\n"
        "Esc to cancel · ctrl+x r to report unwanted prompt"
    )
    assert SessionRunService._is_cli_choice_question(multi) is True
    assert SessionRunService._tmux_multi_select_footer(multi) == (
        "Select with numbers [1-2] (comma- or space-separated for several). Then Enter to submit or Escape to cancel:"
    )

    confirm = (
        "Review your answers\n"
        "y. Submit answers\n"
        "n. Cancel\n"
        "Enter y/n:\n"
        "Esc to cancel · ctrl+x r to report unwanted prompt"
    )
    assert SessionRunService._is_cli_choice_question(confirm) is True
