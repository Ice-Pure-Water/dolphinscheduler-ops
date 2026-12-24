from app.ds.validators import ValidationResult, names, register, validate


def test_unregistered_business_validator_is_explicitly_unverified():
    result = validate("missing", {})
    assert result.status == "unverified"
    assert result.validator is None


def test_registered_validator_returns_bounded_contract_result():
    name = "unit-test-patent-count"
    register(name, lambda context: ValidationResult(
        status="passed" if context.get("count") == 3 else "failed",
        validator=name, summary="count checked", evidence={"count": context.get("count")}))
    assert name in names()
    assert validate(name, {"count": 3}).status == "passed"
