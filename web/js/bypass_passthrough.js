import { app } from "../../scripts/app.js";

// Bypass (Ctrl+B) on easyLLM sends user_prompt, typed or linked, out of "response".
// ComfyUI's own bypass cannot forward typed text, so while the prompt is being built the node
// is treated as active and then replaced by a small passthrough node with the same id.
const NODE_NAME = "EasyLLMNode";
const BYPASS = 4;

// Output types of cheap helper nodes (strings, switches) that are safe to switch on.
const LIGHT_TYPES = new Set(["STRING", "INT", "FLOAT", "BOOLEAN", "*"]);
const nodesOf = (graph) => graph?._nodes ?? graph?.nodes ?? [];

// True for a subgraph holding easyLLM and nothing heavier than text helpers.
function isPromptSubgraph(graph) {
    let hasEasyLLM = false;
    const light = nodesOf(graph).every((n) => {
        if (n.comfyClass === NODE_NAME) return (hasEasyLLM = true);
        if (n.isVirtualNode) return true;
        if (n.subgraph) return (hasEasyLLM = isPromptSubgraph(n.subgraph) || hasEasyLLM);
        return (n.outputs ?? []).every((o) => LIGHT_TYPES.has(o.type));
    });
    return light && hasEasyLLM;
}

// Nodes to switch on while the prompt is built: bypassed easyLLM nodes, plus bypassed
// prompt subgraphs and the bypassed helpers inside them.
function findBypassed(graph, prefix = "", forced = false, found = []) {
    for (const node of nodesOf(graph)) {
        const id = `${prefix}${node.id}`;
        const bypassed = node.mode === BYPASS;
        const wrapper = bypassed && node.subgraph && isPromptSubgraph(node.subgraph);
        // Inside a switched-on subgraph, easyLLM always becomes a passthrough.
        if (wrapper || (bypassed && (forced || node.comfyClass === NODE_NAME))
                || (forced && node.mode === 0 && node.comfyClass === NODE_NAME)) {
            found.push({ node, id, mode: node.mode });
        }
        if (node.subgraph && (node.mode === 0 || wrapper || (forced && bypassed))) {
            findBypassed(node.subgraph, `${id}:`, forced || wrapper, found);
        }
    }
    return found;
}

// The saved workflow (stored in image metadata) must keep the original modes.
function restoreWorkflow(workflow, found) {
    const lists = [workflow, ...(workflow?.definitions?.subgraphs ?? [])];
    for (const { node, id, mode } of found) {
        for (const list of lists) {
            const sameGraph = id.includes(":") ? list.id === node.graph?.id : list === workflow;
            if (!sameGraph) continue;
            for (const saved of list.nodes ?? []) {
                if (saved.id === node.id) saved.mode = mode;
            }
        }
    }
}

app.registerExtension({
    name: "easyLLM.BypassPassthrough",
    setup() {
        const original = app.graphToPrompt;
        app.graphToPrompt = async function (...args) {
            const found = findBypassed(args[0] ?? app.rootGraph ?? app.graph);
            let result;
            try {
                for (const { node } of found) node.mode = 0;
                result = await original.apply(this, args);
            } finally {
                for (const { node, mode } of found) node.mode = mode;
            }
            for (const { node, id } of found) {
                const entry = result.output?.[id];
                if (!entry || node.comfyClass !== NODE_NAME) continue;
                result.output[id] = {
                    class_type: "EasyLLMPassthrough",
                    inputs: { text: entry.inputs.user_prompt ?? "" },
                    _meta: entry._meta,
                };
            }
            restoreWorkflow(result.workflow, found);
            return result;
        };
    },
});
