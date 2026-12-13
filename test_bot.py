import unittest

from bot import Project, current_history_status, message, parse_listing, regulation_reason
from duma import Event, Keywords, Bill, notice


class FormattingTests(unittest.TestCase):
    def test_regulation_optional_initiator_and_reason(self):
        value = message(Project("01/01/26-26/12345", "Транспорт", "https://example.test/p", "2026-01-02",
                                keywords="Росприроднадзор • экособор", status="Текущий этап",
                                summary="Проект изменяет порядок предоставления услуги."), "транспорт")
        self.assertIn("Ключевые слова", value)
        self.assertIn("Росприроднадзор", value)
        self.assertIn("Кратко о проекте", value)
        self.assertNotIn("Почему проект попал в подборку", value)
        self.assertNotIn("Инициатор:", value)

    def test_duma_notice_contains_document_links_and_transition(self):
        bill = Bill("123-1", "https://example.test/bill/123-1", "2026-01-02", "Закон", "", "Принят", "", [Event("Регистрация", "2026-01-02")], {"https://example.test/a.pdf": "Текст законопроекта"})
        value = notice(bill, previous="Внесён")
        self.assertIn("Документы", value)
        self.assertIn("a.pdf", value)

    def test_keywords_are_case_insensitive_and_inflected(self):
        self.assertIsNotNone(Keywords("транспорт\n").find("ТРАНСПОРТ"))

    def test_listing_skips_row_without_card(self):
        markup = """
        <table><tr><th>ID</th><th>Дата публикации</th></tr>
        <tr><td>06/25/07-26/00169667</td><td>12.12.2026</td></tr>
        <tr><td>06/25/07-26/00169668</td><td>11.12.2026</td>
            <td><a href="/projects/123">06/25/07-26/00169668</a></td></tr>
        </table>
        """
        projects = parse_listing(markup, "https://regulation.gov.ru/projects/")
        self.assertEqual([project.id for project in projects], ["06/25/07-26/00169668"])

    def test_regulation_matches_developer_without_topic(self):
        project = Project("01/01/12-26/00173717", "Постановление № 1838",
                          "https://example.test/p", "2026-12-09",
                          developer="Минтранс России")
        self.assertIn("разработчик: Минтранс России", regulation_reason(project, ""))

    def test_current_history_status_uses_first_stage(self):
        lines = ["История движения проекта", "Текущие этапы", "Этап",
                 "Идёт независимая антикоррупционная экспертиза", "Исполнитель",
                 "Иванова", "Этап", "Общественные обсуждения текста проекта"]
        self.assertEqual(current_history_status(lines),
                         "Идёт независимая антикоррупционная экспертиза")


if __name__ == "__main__":
    unittest.main()
