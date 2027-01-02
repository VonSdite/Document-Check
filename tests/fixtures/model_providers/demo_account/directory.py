"""展开授权路由并以实际请求 ID 去重。"""

from app.models.providers.contracts import ModelInfo


def available_models(catalog):
    result = {}
    for group in catalog["groups"]:
        for item in group["routes"]:
            if not item["allowed"]:
                continue
            for route in item["ids"]:
                result.setdefault(
                    route,
                    ModelInfo(
                        id=route,
                        display_name=item.get("title"),
                        context_tokens=item.get("context"),
                        input_tokens=item.get("input"),
                        output_tokens=item.get("output"),
                        supports_images=item.get("vision"),
                        reasoning_efforts=item.get("efforts"),
                        disable_thinking=item.get("disable"),
                    ),
                )
    return list(result.values())
