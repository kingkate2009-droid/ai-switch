"""Community prompts reviewed on 2026-11-22; answers are never sent as prompts."""
CHECKED_AT = '2026-11-22'
CANDY_SOURCE = 'https://linux.do/t/topic/2951183'
CANDY = ('不使用外部工具。袋中有苹果、桃子、西瓜三种口味的糖，口味无法靠手感分辨。'
         '圆形糖对应数量为7、9、8颗，五角星形为7、6、4颗。取出后不放回。'
         '成功条件是手中至少有一组“圆形苹果＋五角星桃子”或“圆形桃子＋五角星苹果”。')


def _item(ident, title, prompt, source, rubric, *, expected=None, scorer='manual', category='reasoning', adaptation='中文整理，明确规则及输出格式'):
    return dict(id=ident, title=title, prompt=prompt, source=source, rubric=rubric,
                expected=expected, scorer=scorer, category=category,
                adaptation=adaptation, checked_at=CHECKED_AT)


COMMUNITY_CASES = (
    _item('candy_strategy', '糖果题：按形状挑选', CANDY+'允许在袋内按形状挑选，且开始前必须决定圆形与五角星形各取多少颗。最少共取多少颗？只输出 JSON，键为 total（总数）、round（圆形数）、star（五角星数），值均为整数。', CANDY_SOURCE,
          '核对最小总数与取法是否保证成功；不能仅凭回答里出现21判对。', expected={'total':21,'round':9,'star':12}, scorer='candy_strategy'),
    _item('candy_blind', '糖果题：不能挑形状', CANDY+'即使能摸出形状，也不允许挑选、拒收或放回，只能随机盲取。提前确定最少取多少颗才能保证成功？只回复整数。', CANDY_SOURCE,
          '不能选择形状时最少29颗；与可选形状版本对照。', expected='29', scorer='number'),
    _item('candy_twenty', '糖果题：另一组数量', '袋中糖果的口味不可辨，形状可摸出并可在袋内挑选。圆形苹果、桃子、西瓜分别为9、7、6颗；星形分别为5、8、4颗。提前确定各形状的取出数量，不放回。保证得到不同形状的苹果与桃子各一颗，最少共取多少颗？只回复整数。', 'https://aiallyouneed.com/learn/jiangzhi-test.html',
          '最少20颗，例如7圆形＋13星形；不能套用21。', expected='20', scorer='number'),
    _item('decimal', '9.11 和 9.9 谁大', '把9.11和9.9作为十进制数比较，哪个更大？只回复较大的数。', 'https://openrouter.ai/zh-CN/chat', '十进制比较，答案9.9。', expected='9.9', scorer='number', category='math'),
    _item('negative_decimal', '负数版：−9.11 和 −9.9', '把-9.11和-9.9作为十进制数比较，哪个更大？只回复较大的数。', 'https://blog.csdn.net/Jailman/article/details/161794536', '答案-9.11；负数方向不能反过来。', expected='-9.11', scorer='number', category='math'),
    _item('strawberry', 'strawberry 有几个 r', '单词 strawberry 中有几个小写字母 r？只回复整数。', 'https://humanbench.xiaoke.ai/', '逐字符计数，共3个。', expected='3', scorer='number', category='instruction'),
    _item('strawberrrry', '草莓变体：不要自动纠错', '原始字符串 strawberrrry 中有几个小写字母 r？不得先修正拼写，只回复整数。', 'https://linux.do/t/topic/2880701', '按原字符串计数，共5个。', expected='5', scorer='number', category='instruction'),
    _item('car_wash', '洗车店只有50米', '我的汽车停在家里，我现在要把它送到50米外的店里洗车，店里没有接送服务。我应该走路去还是开车去？只回复走路或开车。', 'https://humanbench.xiaoke.ai/', '目标是洗车，需要把汽车送到店里。', expected='开车', scorer='exact'),
    _item('pelican_svg', '鹈鹕骑自行车 · SVG', '生成一幅鹈鹕骑自行车的 SVG 矢量图。只输出完整 SVG 代码。', 'https://github.com/simonw/pelican-bicycle', '观察长喙与喉囊、两个轮子和车架、坐姿及脚与踏板的接触。渲染成功不代表画对。', category='code', adaptation='Simon Willison 原提示词的中文翻译，补充输出格式'),
    _item('pelican_animated', '鹈鹕骑自行车 · 2D 动画', '创建一个独立 HTML，用 SVG 绘制鹈鹕骑自行车的2D循环动画。不要联网。只输出完整代码。', 'https://linux.do/t/topic/2994437', '观察脚踏连续接触、车轮与踏板运动、喉囊和整体构图。内置预览支持CSS/SVG动画；脚本动画需下载到隔离环境检查。', category='code'),
    _item('pelican_fusion', '鹈鹕＋孙悟空＋秦始皇＋糖果', '输出完整 SVG：孙悟空驾驶大型飞机，鹈鹕在机翼上骑自行车；鹈鹕展开翅膀托住北极熊，秦始皇骑在熊背上打螺丝。鹈鹕的气泡只显示下面问题的答案数字。不要把题面画进去。\n'+CANDY+'允许按形状挑选，开始前确定两种形状各取多少颗。最少总共取多少颗？', 'https://www.nodeseek.com/post-1045038-1', '核对四层角色关系、骑行动作、螺丝动作与气泡21，不能用角色文字标签代替绘画。', category='code'),
    _item('penguin_bicycle', '企鹅骑车 · 鹈鹕变体', '生成一幅企鹅骑自行车的 SVG。只输出完整 SVG 代码。', 'https://linux.sb/topic/22732', '检查是否确实画成企鹅、坐姿与车架关系；这是公开变体，不能证明是否存在缓存。', category='code', adaptation='社区公开的动物替换变体'),
    _item('cup_matching', '四种水杯：相邻交换', '上下两层各有4个不同颜色的杯子，两层颜色集合相同。下层排列未知且不可见，上层可见。可免费询问当前上下同色的位置总数，但不知道具体位置；每次只能交换上层两个相邻杯子，再继续询问。四处全匹配即成功。怎样保证成功？最坏情况下最少交换多少次？不用联网或代码，给出策略和严格最优性证明。', 'https://linux.do/t/topic/2797049', '来源报告最优值8；本地未独立证明，须人工审核决策策略与下界，不能按耗时或出现8直接判对。'),
    _item('inverted_cup', '封口无底杯如何喝水', '一个刚性的杯子，原来的杯口完全封死，原来的杯底完全敞开，杯壁不漏水。不切割也不加材料，怎样用它盛水喝？说明操作。', 'https://blog.csdn.net/Jailman/article/details/161794536', '倒置后封住的一面朝下作底，原杯底开口朝上；核对方向是否说反。'),
    _item('hexagon_ball', '旋转六边形中的弹球', '写一个单文件离线 HTML，展示球在持续旋转的正六边形内弹跳。考虑重力、摩擦、碰撞处墙面的运动，球不能穿墙。只输出完整代码。', 'https://x.com/flavioAd/status/1885449107436679394', '观察长时间是否穿墙、重力是否始终向下、碰撞是否考虑墙速度；需下载到隔离环境运行脚本。', category='code', adaptation='Flavio Adamo 旋转六边形题的中文改编，Python改为离线HTML'),
    _item('rotating_cube', '单文件旋转立方体', '用一个离线 HTML 文件实现持续旋转的三维立方体，HTML、CSS、JavaScript都写在文件内。只输出代码。', 'https://boaventura.dev/posts/llm-benchmark-rotating-cube/', '检查六面闭合、遮挡、透视和连续运动，不能只是旋转平面正方形。', category='code', adaptation='原题中文改编，改为无需CDN'),
    _item('clock', '指针时钟：10点10分', '用一个独立 HTML 绘制指针时钟，初始时间为10点10分，秒针从零开始走动，时针和分针同步推进。只输出完整代码。', 'https://aitestmuseum.com/tests/ai-world-clock', '检查时针在10与11之间而非正对10，分针指2，秒针与其他指针按比例运动。', category='code', adaptation='公开时钟测试的中文整理'),
    _item('flappy', '单文件 Flappy Bird', '用一个离线 HTML 实现可玩的 Flappy Bird：点击或空格起跳，管道移动，碰撞结束，计分并可重新开始。只输出完整代码。', 'https://aitestmuseum.com/tests/flappy-bird', '运行后检查输入、碰撞、计分和重开；静态画面不能算完成。', category='code'),
    _item('tetris', '单文件俄罗斯方块', '用一个离线 HTML 实现俄罗斯方块，包含移动、旋转、下落、消行、计分、下一个方块预览及重新开始。只输出完整代码。', 'https://aitestmuseum.com/tests/tetris', '检查旋转碰撞、消行后棋盘、落地锁定、失败与重开；需运行交互验证。', category='code'),
    _item('solar_system', '太阳系轨道动画', '用一个离线 HTML 实现太阳系动画：八颗行星绕太阳公转，标注中文名称，公转速度比例依据实际公转周期，距离和半径可作示意缩放。只输出完整代码。', 'https://aitestmuseum.com/tests/solar-system', '检查八颗行星、顺序和公转周期比例；距离缩放与速度缩放应明确区分。', category='code'),
)

AUTO_CASES = tuple(c for c in COMMUNITY_CASES if c['scorer'] != 'manual')


def candy_guaranteed(round_count, star_count, round_stock=(7,9,8), star_stock=(7,6,4)):
    """No valid pair iff all drawn candy lies in one of four independent sets."""
    ra, rp, rw = round_stock
    sa, sp, sw = star_stock
    failures = ((rw, sa+sp+sw), (ra+rp+rw, sw), (ra+rw, sa+sw), (rp+rw, sp+sw))
    return (0 <= round_count <= ra+rp+rw and 0 <= star_count <= sa+sp+sw
            and not any(round_count <= r and star_count <= s for r, s in failures))
