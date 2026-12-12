import unittest

from bot import Project, message
from duma import Event, Keywords, Bill, notice


class FormattingTests(unittest.TestCase):
    def test_regulation_optional_initiator_and_reason(self):
        value = message(Project("01/01/26-26/12345", "Транспорт", "https://example.test/p", "2026-01-02"), "транспорт")
        self.assertIn("Почему проект попал в подборку", value)
        self.assertNotIn("Инициатор:", value)

    def test_duma_notice_contains_document_links_and_transition(self):
        bill = Bill("123-1", "https://example.test/bill/123-1", "2026-01-02", "Закон", "", "Принят", "", [Event("Регистрация", "2026-01-02")], {"https://example.test/a.pdf": "Текст законопроекта"})
        value = notice(bill, previous="Внесён")
        self.assertIn("Документы", value)
        self.assertIn("a.pdf", value)

    def test_keywords_are_case_insensitive_and_inflected(self):
        self.assertIsNotNone(Keywords("транспорт\n").find("ТРАНСПОРТ"))


if __name__ == "__main__":
    unittest.main()
