"""The SDK's calls for model names and descriptions."""

from contextlib import closing

from api_helpers import connect, store_model


def test_naming_a_model_and_going_back(api, sdk):
    project = sdk.create_project("p")["id"]
    with closing(connect(api)) as conn:
        storage, secret = api.app.state.storage, api.app.state.secret
        first = store_model(conn, storage, secret, project).id
        second = store_model(conn, storage, secret, project).id
    sdk.set_model_alias(project, "production", first)
    assert sdk.set_model_alias(project, "production", second)["previous_model_id"] == first
    assert sdk.revert_model_alias(project, "production")["model_id"] == first
    assert [a["name"] for a in sdk.model_aliases(project)] == ["production"]
    sdk.delete_model_alias(project, "production")
    assert sdk.model_aliases(project) == []
    assert sdk.update_model(first, description="May")["description"] == "May"
