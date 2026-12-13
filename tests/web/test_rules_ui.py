from test_whatif import based, opened, t, trained_on


def test_the_rules_of_a_model_are_shown(make_client):
    world, _, _ = opened(make_client)
    url = world.path("/projects/{p}/models/{model}/rules")
    page = world.client.get(url)
    assert page.status_code == 200, page.text
    section = page.text.split('id="rules"')[1].split("</section>")[0]
    assert "petal" in section and "setosa" in section
    assert url in world.client.get(world.path("/projects/{p}/models/{model}/summary")).text


def test_no_rules_without_the_training_data(make_client):
    world, _, _ = opened(make_client)
    trained_on(world, None)
    page = world.client.get(world.path("/projects/{p}/models/{model}/rules"))
    assert page.status_code == 422 and t("rules.no_data") in page.text


def test_rules_of_a_model_with_a_constant_base_column(make_client):
    world, _, _ = opened(make_client)
    page = world.client.get(based(world) + "/rules")
    assert page.status_code == 200, page.text
    assert 'id="rules"' in page.text
