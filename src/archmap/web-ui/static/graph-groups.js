// Folder-grouped view of a big dependency graph.
//
// A file graph of a few hundred nodes is unreadable, so above GROUP_THRESHOLD
// files the UI opens on one node per folder. Folders are cut at the shallowest
// depth that gives at least MIN_GROUPS groups (the first segment alone is often
// just "backend" and "frontend"), but not past the depth where they would
// exceed MAX_GROUPS. Pure functions: no DOM, no Cytoscape.

export const GROUP_THRESHOLD = 150;
const MIN_GROUPS = 8;
const MAX_GROUPS = 60;

export function shouldGroup(fileCount) {
  return fileCount > GROUP_THRESHOLD;
}

/** The folder of `fileId` cut to `depth` segments; "." for a root-level file. */
export function groupKey(fileId, depth) {
  const dirs = String(fileId).replace(/\\/g, "/").split("/").slice(0, -1);
  return dirs.slice(0, depth).join("/") || ".";
}

/**
 * Whether `fileId` is under `folder`. "a/b/." means the files directly in a/b
 * (not in its sub-folders); "." means the files at the project root.
 */
export function inFolder(fileId, folder) {
  if (folder === ".") return !fileId.includes("/");
  if (folder.endsWith("/.")) {
    const parent = folder.slice(0, -2);
    return fileId.startsWith(parent + "/") && !fileId.slice(parent.length + 1).includes("/");
  }
  return fileId.startsWith(folder + "/");
}

export function groupingDepth(fileIds) {
  const maxDepth = Math.max(1, ...fileIds.map(id => String(id).split("/").length - 1));
  let previous = 1;
  for (let depth = 1; depth <= maxDepth; depth++) {
    const count = new Set(fileIds.map(id => groupKey(id, depth))).size;
    if (count > MAX_GROUPS) return depth === 1 ? 1 : previous;
    if (count >= MIN_GROUPS) return depth;
    previous = depth;
  }
  return maxDepth;
}

/**
 * Cytoscape elements for the grouped view: one node per folder (with its file
 * count and whether any file is in a cycle) and one edge per folder pair,
 * weighted by how many file edges it stands for. Edges inside a folder and to
 * external packages are left out.
 *
 * With `prefix`, only the files under that folder are grouped, by their path
 * below it (so a 2,327-file folder opens as its sub-folders); the files
 * directly in it form the group "<prefix>/.".
 */
export function buildGroupedElements(nodes, edges, prefix = null) {
  const files = nodes.filter(n => n.type === "file" && (prefix === null || inFolder(n.id, prefix)));
  const relative = (id) => (prefix === null ? id : id.slice(prefix.length + 1));
  const depth = groupingDepth(files.map(n => relative(n.id)));
  const groupOf = new Map();
  const groups = new Map();
  for (const node of files) {
    const local = groupKey(relative(node.id), depth);
    const key = prefix === null ? local : `${prefix}/${local}`;
    groupOf.set(node.id, key);
    const group = groups.get(key) ?? { count: 0, isCircular: false };
    group.count += 1;
    group.isCircular = group.isCircular || Boolean(node.isCircular);
    groups.set(key, group);
  }

  const links = new Map();
  for (const edge of edges) {
    const from = groupOf.get(edge.source);
    const to = groupOf.get(edge.target);
    if (from === undefined || to === undefined || from === to) continue;
    const id = `gedge:${from}->${to}`;
    const link = links.get(id) ?? { from, to, weight: 0, isCircular: false };
    link.weight += 1;
    link.isCircular = link.isCircular || Boolean(edge.isCircular);
    links.set(id, link);
  }

  const elements = [];
  for (const [key, group] of groups) {
    const here = prefix !== null && key === `${prefix}/.`;
    elements.push({
      data: {
        id: `group:${key}`,
        label: here ? `${prefix} (${group.count} files here)` : `${key} (${group.count})`,
        type: "group",
        folderPath: key,
        count: group.count,
        isCircular: group.isCircular,
      },
    });
  }
  for (const [id, link] of links) {
    elements.push({
      data: {
        id,
        source: `group:${link.from}`,
        target: `group:${link.to}`,
        weight: link.weight,
        isCircular: link.isCircular,
      },
    });
  }
  return { depth, elements };
}
