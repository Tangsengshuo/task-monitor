"""验收展开后的任务组：淡底、树线、轮次、聊天名、双列不交错与交互。
"""
import unittest
from types import SimpleNamespace

try:
    import tkinter as tk
except Exception:                       # pragma: no cover - 无 Tk 时跳过整个文件
    tk = None

import monitor_widgets as mw


def row(status='执行端已回复', direction='13:00  ·  Codex → Gemini', title='T',
        model='m', style='good', project='proj'):
    return (status, direction, title, model, style, project)


@unittest.skipIf(tk is None, '需要 Tk')
class GroupLayoutTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.geometry('820x760+22000+22000')
        self.root.deiconify()
        self.root.update()
        self.cards = mw.TaskCards(self.root, int, ('Times New Roman', 10),
                                  ('Times New Roman', 10, 'bold'))
        self.cards.pack(fill='both', expand=True)
        self.root.update()
        self.records = {
            'new': row(title='第三轮'),
            'mid': row(title='第二轮'),
            'old': row(title='第一轮'),
            'solo': row(title='独立任务', project='独立项目'),
        }
        self.groups = {'sess': ('old', 'mid', 'new')}

    def tearDown(self):
        self.root.destroy()

    # ------------------------------------------------------------------
    # 小工具
    # ------------------------------------------------------------------
    def head(self, gid='sess'):
        return '@group:' + str(gid)

    def texts(self):
        self.root.update()
        return [self.cards.itemcget(i, 'text') for i in self.cards.find_all()
                if self.cards.type(i) == 'text']

    def toggle(self, gid='sess'):
        index = self.cards.keys.index(self.head(gid))
        ax, ay = self.cards._arrow_center(index)
        self.cards._click(SimpleNamespace(x=int(ax), y=int(ay - self.cards.canvasy(0))))
        self.root.update()

    def click_slot(self, index):
        x, y, right, bottom, _ = self.cards._slot(index)
        self.cards._click(SimpleNamespace(x=int((x + right) / 2),
                                          y=int(y + 8 - self.cards.canvasy(0))))
        self.root.update()

    def group_items(self):
        fill = self.cards.group_fill
        edge = self.cards.group_edge
        return [i for i in self.cards.find_all()
                if self.cards.type(i) == 'polygon'
                and self.cards.itemcget(i, 'fill') == fill
                and self.cards.itemcget(i, 'outline') == edge]

    def tree_lines(self):
        ink = self.cards.tree_ink
        return [i for i in self.cards.find_all()
                if self.cards.type(i) == 'line' and self.cards.itemcget(i, 'fill') == ink]

    # ------------------------------------------------------------------
    # 标题与收起状态
    # ------------------------------------------------------------------
    def test_collapsed_face_uses_chat_name_and_counts(self):
        self.cards.set_records(self.records, self.groups, group_titles={'sess': '主聊天'})
        self.root.update()
        self.assertEqual(self.cards.keys, [self.head(), 'solo'])
        self.assertEqual(self.cards.group_titles, {'sess': '主聊天'})
        values = self.texts()
        self.assertIn('主聊天', values)
        self.assertTrue(any('3 轮' in value for value in values))
        self.assertEqual(values.count('m'), 2)  # 独立任务和折叠聊天都显示模型
        self.assertIn('Codex → Gemini', values)
        self.assertNotIn('第三轮', values)
        self.assertEqual(self.cards.key_at(30, 12), 'new')
        self.click_slot(0)
        self.assertEqual(self.cards.selected, 'new')

    def test_missing_chat_title_uses_project_and_chat_id(self):
        self.cards.set_records(self.records, self.groups)
        self.root.update()
        values = self.texts()
        self.assertIn('proj · 聊天 sess', values)
        self.assertNotIn('主聊天', values)
        self.cards.set_records(self.records, self.groups, group_titles={'sess': '聊 A'})
        self.root.update()
        self.assertIn('聊 A', self.texts())

    def test_filtered_rounds_retain_chronological_numbers(self):
        self.cards.set_records(self.records, {'sess': ('old', 'new')}, searching=True,
                               round_numbers={'old': 1, 'new': 3})
        self.assertEqual([k for k in self.cards.keys if k in self.cards._rounds], ['new', 'old'])
        self.assertEqual(self.cards._rounds, {'old': 1, 'new': 3})

    def test_one_round_uses_same_header_and_expands_to_real_receipt(self):
        self.cards.set_records(self.records, {'sess': ('new',)}, group_titles={'sess':'单轮聊天'})
        self.root.update()
        self.assertIn('1 轮', self.texts())
        self.assertNotIn('第三轮', self.texts())
        self.toggle()
        self.assertIn('第三轮', self.texts())
        self.assertEqual(self.cards._rounds['new'], 1)
        self.click_slot(1)
        self.assertEqual(self.cards.selected, 'new')
        self.toggle()
        self.assertNotIn('new', self.cards.keys)

    # ------------------------------------------------------------------
    # 展开后的结构：缩进、轮次、连续淡底、树线收尾
    # ------------------------------------------------------------------
    def test_expanded_group_has_rounds_indent_band_and_ending_tree(self):
        self.cards.set_records(self.records, self.groups, group_titles={'sess': '主聊天'})
        self.root.update()
        self.toggle()
        self.assertEqual(self.cards.keys, [self.head(), 'new', 'mid', 'old', 'solo'])
        values = self.texts()
        for label in ('第 1 轮', '第 2 轮', '第 3 轮'):
            self.assertTrue(any(label in value for value in values), (label, values))
        head_x, head_y, head_right, head_bottom, _ = self.cards._slot(0)
        child_x, child_y, child_right, child_bottom, _ = self.cards._slot(1)
        last_x, last_y, last_right, last_bottom, _ = self.cards._slot(3)
        self.assertGreater(child_x, head_x)
        self.assertLess(child_right, head_right)
        self.assertLess(head_bottom-head_y, child_bottom-child_y)
        self.assertGreater(self.cards._slot(4)[1]-last_bottom, self.cards.gap)
        self.assertGreater(last_y, child_y)

        bands = self.group_items()
        self.assertTrue(bands)
        coords = self.cards.coords(bands[0])
        self.assertLessEqual(min(coords[1::2]), head_y)
        self.assertGreaterEqual(max(coords[1::2]), last_bottom)
        self.assertGreater(max(coords[1::2]) - min(coords[1::2]),
                           self.cards.pitch * 2)

        lines = self.tree_lines()
        self.assertGreaterEqual(len(lines), 1 + 3)
        stem = [line for line in lines
                if self.cards.coords(line)[0] == self.cards.coords(line)[2]]
        self.assertEqual(len(stem), 1)
        x0, y0, x1, y1 = self.cards.coords(stem[0])
        last_center = last_y + (last_bottom - last_y) / 2
        self.assertAlmostEqual(y1, last_center, delta=1)
        self.assertAlmostEqual(x0, head_x + self.cards.px(7), delta=1)
        stubs = [line for line in lines if line != stem[0]]
        self.assertEqual(len(stubs), 3)
        for line in stubs:
            sx0, sy0, sx1, sy1 = self.cards.coords(line)
            self.assertAlmostEqual(sy0, sy1, delta=0.5)
            self.assertGreater(sx1, sx0)
        # 树线不越过末轮卡片。
        for line in lines:
            self.assertLessEqual(max(self.cards.coords(line)[1::2]), last_bottom + 1)

    # ------------------------------------------------------------------
    # 双列：整组一段，不与别的任务交错
    # ------------------------------------------------------------------
    def test_two_column_group_block_never_interleaves(self):
        self.assertEqual(self.cards.columns, 2)
        self.cards.set_records(self.records, self.groups)
        self.root.update()
        self.toggle()
        start, height = self.cards._blocks['sess']
        self.assertEqual(height, 4)          # 组头 + 3 轮
        cells = self.cards._cells[start:start + height]
        self.assertTrue(all(col == 0 for col, _row in cells), cells)
        rows = [r for _col, r in cells]
        self.assertEqual(rows, list(range(rows[0], rows[0] + height)))
        for index in range(start,start+height):
            left,top,right,bottom,_=self.cards._slot(index)
            self.assertGreater(right,self.cards.winfo_width()*.9)
            self.assertEqual(self.cards._index_at(right-5,(top+bottom)/2-self.cards.canvasy(0)),index)
        # 其余任务排在整块之后。
        solo_cell = self.cards._cells[self.cards.keys.index('solo')]
        self.assertGreater(solo_cell[1], rows[-1])

    def test_single_column_layout_is_unchanged(self):
        self.root.geometry('420x760+22000+22000')
        self.root.update()
        self.assertEqual(self.cards.columns, 1)
        self.cards.set_records(self.records, self.groups)
        self.root.update()
        self.toggle()
        cells = self.cards._cells
        self.assertTrue(all(col == 0 for col, _row in cells))
        self.assertEqual([r for _c, r in cells], list(range(len(cells))))
        self.assertEqual(float(self.cards.cget('scrollregion').split()[-1]),
                         self.cards._row_edges[-1])

    # ------------------------------------------------------------------
    # 点击、键盘、滚动与未读
    # ------------------------------------------------------------------
    def test_click_each_round_and_toggle_arrow(self):
        self.cards.set_records(self.records, self.groups)
        self.root.update()
        self.toggle()
        self.assertEqual(self.cards.keys, [self.head(), 'new', 'mid', 'old', 'solo'])
        for index, expected in ((1, 'new'), (2, 'mid'), (3, 'old')):
            self.click_slot(index)
            self.assertEqual(self.cards.selected, expected)
        self.click_slot(0)                   # 面：选最新
        self.assertEqual(self.cards.selected, 'new')
        self.toggle()                        # 箭头：收起
        self.assertEqual(self.cards.keys, [self.head(), 'solo'])
        self.assertEqual(self.cards.selected, 'new')
        self.toggle()                        # 再展开
        self.assertIn('old', self.cards.keys)

    def test_keyboard_navigation_and_reveal_keep_real_ids(self):
        self.cards.set_records(self.records, self.groups)
        self.root.update()
        self.cards.selection_set('old')
        self.assertEqual(self.cards.keys, [self.head(), 'solo'])
        self.cards._navigate(SimpleNamespace(keysym='Down'))
        self.assertEqual(self.cards.selected, 'solo')
        self.cards._navigate(SimpleNamespace(keysym='Up'))
        self.assertEqual(self.cards.selected, 'new')
        self.cards.reveal('old')
        self.assertIn('old', self.cards.keys)
        self.assertEqual(self.cards.selected, 'new')
        self.cards._navigate(SimpleNamespace(keysym='End'))
        self.assertEqual(self.cards.selected, self.cards.keys[-1])
        self.assertIn(self.cards.selected, self.records)

    def test_group_header_marks_unread_and_children_show_their_own_status(self):
        records = dict(self.records)
        records['mid'] = row(status='失败', style='bad', title='第二轮')
        self.cards.set_records(records, self.groups, group_titles={'sess':'主聊天'})
        self.cards.set_unread({'new'})
        self.root.update()
        self.assertTrue(self.cards.find_withtag('unread'))
        self.assertNotIn('第三轮', self.texts())
        self.toggle()
        self.assertTrue(any('失败' in value for value in self.texts()))
        self.assertEqual(self.texts().count('第三轮'), 1)
        first_line = next(i for i in self.cards.find_all() if self.cards.type(i)=='text'
                          and self.cards.itemcget(i,'text').startswith('第 3 轮 · Codex → Gemini'))
        title = next(i for i in self.cards.find_all() if self.cards.type(i)=='text'
                     and self.cards.itemcget(i,'text')=='第三轮')
        self.assertLessEqual(self.cards.bbox(first_line)[3], self.cards.bbox(title)[1])

    def test_refresh_keeps_collapse_state_and_old_selection(self):
        self.cards.set_records(self.records, self.groups)
        self.root.update()
        self.toggle()
        self.cards.selection_set('old')
        self.root.update()
        self.toggle()
        self.assertEqual(self.cards.keys, [self.head(), 'solo'])
        self.cards.set_records(dict(self.records), self.groups)
        self.root.update()
        self.assertEqual(self.cards.keys, [self.head(), 'solo'])
        self.assertEqual(self.cards.selected, 'old')
        active = dict(self.records)
        active['new'] = row(status='执行中', style='active', title='第三轮')
        self.cards.set_records(active, self.groups)
        self.root.update()
        self.assertEqual(self.cards.selected, 'old')

    def test_searching_expands_then_restores_manual_state(self):
        self.cards.set_records(self.records, self.groups)
        self.root.update()
        self.assertNotIn('old', self.cards.keys)
        self.cards.set_records(self.records, self.groups, searching=True)
        self.root.update()
        self.assertIn('old', self.cards.keys)
        self.cards.set_records(self.records, self.groups, searching=False)
        self.root.update()
        self.assertNotIn('old', self.cards.keys)
        self.toggle()                        # 手动展开
        self.cards.set_records(self.records, self.groups, searching=True)
        self.cards.set_records(self.records, self.groups, searching=False)
        self.assertIn('old', self.cards.keys)

    def test_virtual_paint_and_scroll_keep_group_chrome(self):
        # 组拉长到超过一屏：滚到组内时组头离开视口，淡底和树线仍要绘制。
        members = ['r%02d' % n for n in range(10)]
        ordered = {key: row(title='轮次 %02d' % n) for n, key in enumerate(members)}
        ordered.update(('s%02d' % n, row(title='任务 %02d' % n)) for n in range(10))
        self.cards.set_records(ordered, {'sess': tuple(members)},
                               group_titles={'sess': '主聊天'})
        self.root.update()
        self.toggle()
        self.assertGreater(self.cards._blocks['sess'][1], 8)
        self.cards.yview_moveto(0.5)
        self.root.update()
        values = self.texts()
        self.assertTrue(self.group_items(), '滚动到组内后淡底仍应绘制')
        self.assertTrue(self.tree_lines(), '滚动到组内后树线仍应绘制')
        self.assertNotIn('主聊天', values)      # 组头已滚出视口
        self.assertTrue(any(value.startswith('轮次 ') for value in values))
        # 滚动后点击可见的子卡仍返回真实任务 ID。
        first_row = self.cards._row_at(self.cards.canvasy(0))
        visible = [(i, self.cards.keys[i]) for i, (col, r) in enumerate(self.cards._cells)
                   if r >= first_row and self.cards.keys[i] in members]
        index, key = visible[0]
        self.click_slot(index)
        self.assertEqual(self.cards.selected, key)
        self.assertIn(key, ordered)

    def test_backward_compatible_call_without_groups(self):
        self.cards.set_records({'a': row(title='A'), 'b': row(title='B')})
        self.root.update()
        self.assertEqual(self.cards.keys, ['a', 'b'])
        self.assertEqual(self.cards._blocks, {})
        self.assertFalse(self.group_items())


if __name__ == '__main__':
    unittest.main()
