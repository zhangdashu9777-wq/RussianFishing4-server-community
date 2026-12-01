"""Desktop skill editing with no network or real account database."""
import unittest
from unittest.mock import patch

import admin_console as ui
from rf4state import skills


class SkillEditorTests(unittest.TestCase):
    def setUp(self):
        self.app = ui.Console()
        self.app.withdraw()
        self.app.selected = 123
        self.app.skill_values = {1: 125.5, 6: 450, 11: 180}
        self.app.edit_skill()

    def tearDown(self):
        self.app.pool.shutdown(wait=True)
        self.app.destroy()

    def test_shortcut_prefills_current_and_category_change_uses_own_value(self):
        self.assertEqual(self.app.action_key(), "set_skill")
        self.assertEqual(self.app.field_values["progress"].get(), "125.5")
        self.app.field_values["category"].set(ui.SKILL_CHOICES[5])
        self.app.fill_skill()
        self.assertEqual(self.app.field_values["progress"].get(), "450")
        self.assertIn("1000%", self.app.help.get())
        self.app.field_values["category"].set(ui.SKILL_CHOICES[8])
        self.app.fill_skill()
        self.assertEqual(self.app.field_values["progress"].get(), "0")

    def test_preview_sends_category_id_and_percent_through_existing_api(self):
        self.app.field_values["category"].set(ui.SKILL_CHOICES[10])
        self.app.fill_skill()
        self.app.field_values["progress"].set("199.5")
        self.app.reason.set("调整海钓熟练度")
        with patch.object(ui.messagebox, "askyesno", return_value=True) as confirm, patch.object(self.app, "retry"):
            self.app.preview()
        self.assertEqual(self.app.pending["userid"], 123)
        self.assertEqual(self.app.pending["params"], {"category": 11, "progress": 199.5})
        self.assertIn("海洋钓鱼", confirm.call_args.args[1])
        self.assertIn("180%", confirm.call_args.args[1])
        self.assertIn("199.5%", confirm.call_args.args[1])

    def test_invalid_percent_never_reaches_confirmation_or_api(self):
        self.app.reason.set("验证边界")
        for value in ("nan", "inf", "-1", "200.1", "文本"):
            with self.subTest(value=value), patch.object(ui.messagebox, "askyesno") as confirm, \
                    patch.object(ui.messagebox, "showerror") as error, patch.object(self.app, "retry") as retry:
                self.app.field_values["progress"].set(value)
                self.app.preview()
                error.assert_called_once()
                confirm.assert_not_called()
                retry.assert_not_called()
                self.assertIsNone(self.app.pending)

    def test_switch_player_refreshes_skill_form(self):
        row = dict(userid=456, name="测试", login_name="test", level=1, exp=0, money=0, gold=0,
                   place=None, inventory_count=0, allocated_points=0, premium_until=0, last_login=0,
                   policy={"banned": False, "muted": False, "confined": False},
                   skills=[{"category": 1, "progress": 42.25}])
        self.app.show_account(row)
        self.assertEqual(self.app.selected, 456)
        self.assertEqual(self.app.field_values["progress"].get(), "42.25")
        self.assertIn("浮子钓鱼：42.25%", self.app.details.get("1.0", "end"))

    def test_desktop_caps_match_backend_for_all_categories(self):
        for category in skills.ALL_CATEGORIES:
            self.assertEqual(ui.SKILL_CAPS[category], skills.max_progress(category))
            self.assertEqual(ui.skill_progress("0", category), 0)
            self.assertEqual(ui.skill_progress(str(skills.max_progress(category)), category), skills.max_progress(category))


if __name__ == "__main__":
    unittest.main()
