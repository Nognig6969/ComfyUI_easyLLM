import { app } from "../../scripts/app.js";

// Shows one image input at first; whenever the last visible one gets a link, the next appears (max 9).
const NODE_NAME = "EasyLLMNode";
const MAX_IMAGES = 9;
const IMAGE_RE = /^image_(\d+)$/;

function imageNumber(input) {
    const m = IMAGE_RE.exec(input?.name ?? "");
    return m ? parseInt(m[1], 10) : null;
}

function syncImageInputs(node) {
    if (node._syncingImages) return;
    node._syncingImages = true;
    try {
        // Highest image slot that currently has a link.
        let highest = 0;
        for (const input of node.inputs ?? []) {
            const n = imageNumber(input);
            if (n !== null && input.link != null) highest = Math.max(highest, n);
        }
        const wanted = Math.min(MAX_IMAGES, highest + 1);

        // Remove unlinked slots beyond what is needed.
        for (let i = (node.inputs?.length ?? 0) - 1; i >= 0; i--) {
            const n = imageNumber(node.inputs[i]);
            if (n !== null && n > wanted && node.inputs[i].link == null) node.removeInput(i);
        }
        // Add any missing slots up to the wanted count, in order.
        for (let n = 1; n <= wanted; n++) {
            const exists = (node.inputs ?? []).some((inp) => inp.name === `image_${n}`);
            if (!exists) node.addInput(`image_${n}`, "IMAGE");
        }

        const size = node.computeSize();
        node.setSize([Math.max(node.size[0], size[0]), Math.max(node.size[1], size[1])]);
        node.setDirtyCanvas(true, true);
    } finally {
        node._syncingImages = false;
    }
}

console.log("[easyLLM] dynamic image inputs extension loaded");

app.registerExtension({
    name: "easyLLM.DynamicImageInputs",
    // Fires for every node instance (new or loaded); sync now and again once the frontend has
    // finished building the node, since some frontend versions add inputs after creation.
    nodeCreated(node) {
        if (node.comfyClass !== NODE_NAME) return;
        syncImageInputs(node);
        setTimeout(() => syncImageInputs(node), 0);
        setTimeout(() => syncImageInputs(node), 250);
    },
    async beforeRegisterNodeDef(nodeType, nodeData) {
        if (nodeData.name !== NODE_NAME) return;

        const onNodeCreated = nodeType.prototype.onNodeCreated;
        nodeType.prototype.onNodeCreated = function () {
            const r = onNodeCreated?.apply(this, arguments);
            syncImageInputs(this);
            return r;
        };

        const onConfigure = nodeType.prototype.onConfigure;
        nodeType.prototype.onConfigure = function () {
            const r = onConfigure?.apply(this, arguments);
            syncImageInputs(this);
            return r;
        };

        const onConnectionsChange = nodeType.prototype.onConnectionsChange;
        nodeType.prototype.onConnectionsChange = function (type) {
            const r = onConnectionsChange?.apply(this, arguments);
            if (type === LiteGraph.INPUT) syncImageInputs(this);
            return r;
        };
    },
});
