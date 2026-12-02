import lib.const

# Whitespace-normalized script: one line, single spaces between tokens.
normalizedScript = lambda pool: NodePool -> str {
    " ".join([line.strip() for line in CreateNodePool("cluster", "rg", "sub", pool, serviceConnection = "sc").inputs.inlineScript.split("\n")])
}

test_autoscaler_and_os_disk_flags = lambda {
    script = normalizedScript(NodePool {
        name = "userpool"
        sku = "Standard_D8s_v3"
        count = 1
        minCount = 1
        maxCount = 10
        osDiskType = "Ephemeral"
    })
    assert script.strip().endswith("--node-vm-size \"Standard_D8s_v3\" \\ --mode User \\ --enable-cluster-autoscaler \\ --min-count 1 \\ --max-count 10 \\ --node-osdisk-type Ephemeral"), script
}

test_no_autoscaler_or_os_disk_flags_by_default = lambda {
    script = normalizedScript(NodePool {
        name = "workerpool0"
        sku = "Standard_D8s_v4"
        count = 4
    })
    assert "--node-vm-size \"Standard_D8s_v4\" \\ --mode User" in script, script
    assert all flag in ["--enable-cluster-autoscaler", "--min-count", "--max-count", "--node-osdisk-type"] {
        flag not in script
    }, script
}

test_service_connection_defaults_and_overrides = lambda {
    pool = NodePool {
        name = "workerpool"
        sku = "Standard_D8s_v4"
        count = 4
    }
    defaultStep = CreateNodePool(
        "cluster",
        "rg",
        "sub",
        pool
    )
    customStep = CreateNodePool(
        "cluster",
        "rg",
        "sub",
        pool,
        noWait = True,
        serviceConnection = "custom-connection"
    )
    positionalStep = CreateNodePool(
        "cluster",
        "rg",
        "sub",
        pool,
        True,
        "custom-connection"
    )
    assert defaultStep.inputs.azureSubscription == const.DEFAULT_SERVICE_CONNECTION
    assert customStep.inputs.azureSubscription == "custom-connection"
    assert positionalStep.inputs.azureSubscription == "custom-connection"
    assert customStep.inputs.inlineScript == positionalStep.inputs.inlineScript
    assert "--no-wait" in customStep.inputs.inlineScript
    assert "--no-wait" not in defaultStep.inputs.inlineScript
}
