"""One directed migration: keep the source identity, attest the actual runtime and device."""

from pvi_core.kernel.tag_types import checksum, require

SOURCE = "d7afdb8eb1a3dc51330cd9b1c934de721f562fb45a0566cf419d36c9633bce2e"
RUNTIME = "cf136bd37f0924028311869485abc3a700b74addd3016d28bbade3d1762f08f4"
OLD_GPU = "bbadb7200bdef7c14e43b8caef20b28de945f1f1803c6b1f1ee26571278ebc5f"
NEW_GPU = "939826dfa404d0d1e4ac53958d3746a4f20d5b9daa078acfe47dca7103035d6c"
# The registry keeps a stable source even when a new device executes the model.
# IDs are hashes of canonical recipes; no file/path or device UUID enters them.
CPU = "a557311ca3f374859b337ec3754b2b7558b6a3ac1bb79df5121f96a46ef42283"
BRIDGED = {
    CPU: None,
    NEW_GPU: "12.0",
    "a991db1974dffa71b89860a72c2447b7b82ac97668b0779bb73a625261f17f33": "8.0",
    "1a2bd566b7e27a416ce6533829b9e725ce02830fe63fa8cda482fff84fe94b06": "8.6",
    "e3bbab267c9fd6bbfe94bc3b1793c3e02dc273f6c193ce75ed2be2a910794317": "8.9",
    "ded550b2748a825a45e3b1d1d930db68b69dae5915663539b5a3355b314c0a63": "9.0",
}
NATIVE = frozenset({
    "967a3c369967d6e713e75ce4e11f71dbc330da88688cdca9a698cbd4c085f761",
    "801207bcde8315b8006b5937e09a04f9ac1912357434fc640d66a1a19bb7c59f",
    "11946d6a1d161b4a50de76e4d2c556cc53b9b47b5f3537bcbe478d3af585d545",
    "93134940c0243a68e8971487b9dec609120c54f24054209c2dd2100e647f8ac9",
    "c5ed1020811e12f5709b9337303e4cf72c8f5183859f223004e9b35608fe637a",
    "68cbcb5e5f0663f94f347735d62b1d8f0681f49e9645d27a0d9656ff22e13718",
})
KEY = "pixai-runtime:" + SOURCE


def compatible_recipe(runtime_recipe, *, device_verified=False):
    require(runtime_recipe["fingerprint"] == RUNTIME, "MODEL_RUNTIME_MISMATCH")
    recipe = runtime_recipe | {
        "fingerprint": SOURCE,
        "runtime_parameters": runtime_recipe["runtime_parameters"] | {"runtime_fingerprint": RUNTIME},
    }
    require(checksum(recipe) in (BRIDGED if device_verified else {NEW_GPU}), "MODEL_EXECUTION_RECIPE_INVALID")
    return recipe


def accepts(source, requested, actual):
    return requested == actual or (source == SOURCE and requested == NEW_GPU and actual == OLD_GPU)


def retains_assignment(source, requested, actual):
    """Only an already-bound READY result can survive a change in precision.

    Never use for inference cache lookup or to substitute a frozen receipt.
    """
    if source == SOURCE:
        return requested in BRIDGED and (actual in BRIDGED or actual == OLD_GPU)
    return source == RUNTIME and requested in NATIVE and actual in NATIVE


def input_fingerprint(source, recipe_id):
    if recipe_id in BRIDGED:
        require(source == SOURCE, "MODEL_EXECUTION_RECIPE_INVALID")
        return RUNTIME
    return source
