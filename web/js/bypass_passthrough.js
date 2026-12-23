import { app } from "../../scripts/app.js";

// Bypass (Ctrl+B) on easyLLM sends user_prompt, typed or linked, out of "response".
// ComfyUI's own bypass cannot forward typed text, so while the prompt is being built the node
// is treated as active and then replaced by a small passthrough node with the same id.
const NODE_NAME = "EasyLLMNode";
const BYPASS = 4;

function findBypassed(graph, prefix = "", found = []) {
    for (const node of graph?._nodes ?? graph?.nodes ?? []) {
        const id = `${prefix}${node.id}`;
        if (node.comfyClass === NODE_NAME && node.mode === BYPASS) found.push({ node, id });
        else if (node.subgraph && node.mode === 0) findBypassed(node.subgraph, `${id}:`, found);
    }
    return found;
}

// The saved workflow (stored in image metadata) must still show the node as bypassed.
function restoreWorkflow(workflow, found) {
    const lists = [workflow, ...(workflow?.definitions?.subgraphs ?? [])];
    for (const { node, id } of found) {
        for (const list of lists) {
            const sameGraph = id.includes(":") ? list.id === node.graph?.id : list === workflow;
            if (!sameGraph) continue;
            for (const saved of list.nodes ?? []) {
                if (saved.id === node.id) saved.mode = BYPASS;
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
                for (const { node } of found) node.mode = BYPASS;
            }
            for (const { id } of found) {
                const entry = result.output?.[id];
                if (!entry) continue;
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
