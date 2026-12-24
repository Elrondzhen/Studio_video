"""剧本写作: 分集计划 -> 场景级剧本(动作/对白/旁白/情绪)"""
from __future__ import annotations

from .base import BaseAgent


class ScriptWriter(BaseAgent):
    name = "script_writer"
    system = """你是短片编剧。把分集梗概扩写为可拍摄的场景剧本。
要求: 场景数 3-6 个; 每个场景给出画面动作、对白(如有)、旁白(如有)、情绪基调;
台词口语化、信息密度高; 总时长贴近 target_duration。
只输出 JSON，格式:
{
  "episode": 1, "title": "分集标题",
  "scenes": [
    {"scene_id": 1, "location": "地点", "time": "时间/光线",
     "action": "画面中发生的动作(具体可视化)",
     "dialogue": [{"character": "角色", "line": "台词"}],
     "narration": "旁白文本(可为空字符串)", "mood": "情绪基调",
     "duration_hint": 8}
  ]
}"""

    def write(self, episode_plan: dict, style_bible: dict, characters: list,
              language: str = "zh") -> dict:
        payload = {
            "task": "扩写分集剧本", "language": language,
            "episode_plan": episode_plan, "characters": characters,
            "style_bible": style_bible,
        }
        idx = episode_plan.get("index", 1)
        mock = {
            "episode": idx, "title": episode_plan.get("title", f"第{idx}集"),
            "scenes": [
                {"scene_id": 1, "location": "电台直播间", "time": "深夜，冷色台灯",
                 "action": "林晚盯着调音台，指示灯突然全部变红",
                 "dialogue": [{"character": "林晚", "line": "……导播？是你吗？"}],
                 "narration": "凌晨两点，直播间只剩她一个人。", "mood": "不安", "duration_hint": 8},
                {"scene_id": 2, "location": "电台走廊", "time": "深夜，应急灯闪烁",
                 "action": "林晚举着手机沿走廊前行，尽头的安全出口标志忽明忽暗",
                 "dialogue": [], "narration": "信号源指向大楼深处。", "mood": "紧张", "duration_hint": 7},
                {"scene_id": 3, "location": "废弃发射室", "time": "深夜，月光透窗",
                 "action": "尘封的发射设备自行启动，磁带缓缓转动",
                 "dialogue": [{"character": "林晚", "line": "这里……十年前就断电了。"}],
                 "narration": "", "mood": "恐惧", "duration_hint": 7},
            ],
        }
        return self.ask_json(payload, mock=mock)