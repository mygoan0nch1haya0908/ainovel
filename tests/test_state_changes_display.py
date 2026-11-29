from ainovel.web.routes import templates


def render(value):
    return templates.env.get_template('components/state_changes.html').module.state_changes(value)


def test_nested_changes_are_readable_and_raw_data_is_collapsed():
    html=str(render({'characters':{'主角':{'location':'城门','alive':True}},'items':['令牌已交出'],'unknown_field':0}))
    assert '人物' in html and '位置' in html and '城门' in html
    assert '令牌已交出' in html and 'unknown_field' in html
    assert '是' in html and '>0<' in html
    assert '<details>' in html and '查看原始数据' in html
    assert '<details open' not in html


def test_empty_changes_do_not_claim_author_confirmation():
    html=str(render({}))
    assert '未记录状态变化' in html
    assert '已确认无变化' not in html


def test_values_are_escaped_and_null_is_distinct_from_false():
    html=str(render({'人物':'<script>alert(1)</script>','active':False,'missing':None}))
    assert '<script>' not in html and '&lt;script&gt;' in html
    assert '否' in html and '未提供' in html
