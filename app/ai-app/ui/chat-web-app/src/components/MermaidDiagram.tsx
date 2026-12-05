import mermaid from 'mermaid';
import {useEffect, useRef, useState} from 'react';
import {Loader2} from "lucide-react";

// Diagrams come from agent and user text, and the SVG is inserted as HTML below.
// 'strict' makes mermaid sanitize labels and drop javascript: links and click
// bindings; 'loose' keeps them, so it must not be used here.
mermaid.initialize({
    startOnLoad: false,
    securityLevel: 'strict',
    theme: "default",
    fontFamily: 'Inter, ui-sans-serif, system-ui',
});

const svgCache = new Map<string, string>();

function MermaidDiagram({chart}: { chart: string }) {
    const [svg, setSvg] = useState<string>(svgCache.get(chart) || "");
    const [rendering, setRendering] = useState(false);

    const idRef = useRef(`mmd-${Math.random().toString(36).slice(2)}`);

    useEffect(() => {
        if (svg) {
            console.debug(`Using cached SVG (${idRef.current})`)
        } else {
            setRendering(true);
            mermaid.render(idRef.current, chart).then((svg) => {
                svgCache.set(chart, svg.svg)
                setSvg(svg.svg)
                console.debug(`MermaidDiagram rendered (${idRef.current})`);
            }).catch((e) => {
                console.error(e);
            }).finally(() => setRendering(false));
        }
    }, [chart, svg]);

    if (rendering) {
        return <Loader2 className="animate-spin"/>
    }
    return <div dangerouslySetInnerHTML={{__html: svg}}/>;
}

export default MermaidDiagram;