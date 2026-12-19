import unittest

from bot import (Project, current_history_status, is_primary_document, message,
                 parse_listing, parse_llm_result, regulation_reason, summary_section)
from duma import Event, Keywords, Bill, notice


class FormattingTests(unittest.TestCase):
    def test_regulation_optional_initiator_and_reason(self):
        value = message(Project("01/01/26-26/12345", "Транспорт", "https://example.test/p", "2026-01-02",
                                keywords="Росприроднадзор • экособор", status="Текущий этап",
                                summary="Проект изменяет порядок предоставления услуги."), "транспорт")
        self.assertIn("Ключевые слова", value)
        self.assertIn("Росприроднадзор", value)
        self.assertIn("Краткое содержание", value)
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

    def test_listing_reads_keywords_column(self):
        markup = """
        <table><tr><th>Наименование</th><th>Ключевые слова</th>
        <th>Орган государственной власти</th><th>ID проекта</th><th>Дата публикации</th></tr>
        <tr><td><a href="/projects/173752/">О внесении изменений в приказ ФАС России</a></td>
        <td>железнодорожный транспорт • пассажирские перевозки</td><td>ФАС России</td>
        <td>04/15/12-26/00173752</td><td>10 декабря 2026</td></tr></table>
        """
        project = parse_listing(markup, "https://regulation.gov.ru/projects/")[0]
        self.assertEqual(project.keywords, "железнодорожный транспорт • пассажирские перевозки")

    def test_listing_uses_explicit_grid_column_indexes(self):
        markup = """
        <div role="grid">
          <div role="row">
            <div role="columnheader" aria-colindex="1">Наименование</div>
            <div role="columnheader" aria-colindex="2">Ключевые слова</div>
            <div role="columnheader" aria-colindex="3">Орган государственной власти</div>
            <div role="columnheader" aria-colindex="4">ID проекта</div>
            <div role="columnheader" aria-colindex="5">Дата публикации</div>
          </div>
          <div role="row">
            <div role="gridcell" aria-colindex="1"><a href="/projects/173752/">Проект ФАС</a></div>
            <div role="gridcell" aria-colindex="2">железнодорожный транспорт</div>
            <div role="gridcell" aria-colindex="3">ФАС России</div>
            <div role="gridcell" aria-colindex="4">04/15/12-26/00173752</div>
            <div role="gridcell" aria-colindex="5">10 декабря 2026</div>
          </div>
        </div>
        """
        project = parse_listing(markup, "https://regulation.gov.ru/projects/")[0]
        self.assertEqual(project.keywords, "железнодорожный транспорт")

    def test_regulation_matches_railway_topic_without_selected_developer(self):
        project = Project("04/15/12-26/00173752", "Об индексации платы за услуги по использованию инфраструктуры железнодорожного транспорта",
                          "https://example.test/p", "2026-12-10", developer="ФАС России")
        self.assertIsNotNone(regulation_reason(project, ""))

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

    def test_summary_section_extracts_portal_description(self):
        self.assertEqual(
            summary_section(["Суть проекта", "Проект меняет порядок расчёта платы.",
                             "Разработчик", "ФАС России"]),
            "Проект меняет порядок расчёта платы.",
        )

    def test_gigachat_result_parses_json(self):
        result = parse_llm_result(
            '{"related": true, "summary": "Меняет порядок субсидирования.", '
            '"reason": "Связано с транспортной отраслью."}'
        )
        self.assertTrue(result.related)
        self.assertEqual(result.summary, "Меняет порядок субсидирования.")

    def test_primary_document_ignores_service_file(self):
        self.assertTrue(is_primary_document("1_Проект приказа.docx"))
        self.assertTrue(is_primary_document("Текст приказа Минтранса.pdf"))
        self.assertFalse(is_primary_document("Информация о порядке размещения проекта.pdf"))


if __name__ == "__main__":
    unittest.main()
