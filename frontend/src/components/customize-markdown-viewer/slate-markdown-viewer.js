import React, { useEffect, useMemo, useState } from 'react';
import { ELementTypes, mdStringToSlate } from '@seafile/seafile-editor';
import SlateViewer from '@seafile/seafile-editor/dist/editors/slate-viewer';
import slugid from 'slugid';

function mapImages(nodes, transform) {
  return nodes.map(node => {
    if (node.type === ELementTypes.IMAGE) return transform(node);
    return node.children ? { ...node, children: mapImages(node.children, transform) } : node;
  });
}

const SlateMarkdownViewer = ({ value, beforeRenderCallback, resolveImage, loadImages, ...props }) => {
  const { nodes, images } = useMemo(() => {
    let parsed;
    try {
      parsed = mdStringToSlate(value);
    } catch {
      parsed = [{ type: ELementTypes.PARAGRAPH, children: [{ text: value }] }];
    }
    const images = new Map();
    const nodes = resolveImage ? mapImages(parsed, node => {
      const src = node.data.src;
      if (!images.has(src)) images.set(src, resolveImage(src));
      const resolved = images.get(src);
      return { ...node, data: { ...node.data, src: typeof resolved === 'function' ? undefined : resolved, originalSrc: src } };
    }) : parsed;
    return { nodes, images };
  }, [value, resolveImage]);
  const [loaded, setLoaded] = useState(null);

  useEffect(() => {
    beforeRenderCallback?.(nodes);
  }, [beforeRenderCallback, nodes]);

  useEffect(() => {
    if (!loadImages) return;
    const requests = [...images].filter(([, resolution]) => typeof resolution === 'function');
    if (!requests.length) return;
    const controller = new AbortController();
    const objectUrls = [];
    for (const [src, load] of requests) {
      load(controller.signal).then(blob => {
        if (controller.signal.aborted || !blob?.type.startsWith('image/')) return;
        const objectUrl = URL.createObjectURL(blob);
        objectUrls.push(objectUrl);
        setLoaded(previous => ({
          images,
          urls: { ...(previous?.images === images ? previous.urls : {}), [src]: objectUrl },
        }));
      }).catch(() => {});
    }
    return () => {
      controller.abort();
      objectUrls.forEach(url => URL.revokeObjectURL(url));
    };
  }, [images, loadImages]);

  const { displayNodes, revision } = useMemo(() => {
    if (!loadImages || loaded?.images !== images) return { displayNodes: nodes };
    const displayNodes = mapImages(nodes, node => {
      const src = loaded.urls[node.data.originalSrc];
      return src ? { ...node, data: { ...node.data, src } } : node;
    });
    return { displayNodes, revision: slugid.nice() };
  }, [nodes, images, loaded, loadImages]);

  // Remount only to display the resolved image URLs, not for streamed text.
  return <SlateViewer key={revision} value={displayNodes} {...props} />;
};

export default SlateMarkdownViewer;
