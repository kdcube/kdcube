import { useEffect, useState } from "react";
import { RNFile } from "../../../../features/chatController/chatBase.ts";
import { getResourceByRN, downloadBlob } from "../../../../app/api/utils.ts";

// Opened in a tab of its own a picture is a page at the app's address, and an SVG can carry a script.
const OPENS_ALONE = new Set(["image/png", "image/jpeg", "image/gif", "image/webp"]);

interface LoadedPicture {
    url: string;
    opensAlone: boolean;
}

const useResourceObjectUrl = (rn: string): LoadedPicture | null => {
    const [picture, setPicture] = useState<LoadedPicture | null>(null);
    useEffect(() => {
        if (!rn) return;
        let cancelled = false;
        let obj: string | null = null;
        (async () => {
            try {
                const resource = await getResourceByRN(rn);
                const downloadUrl = resource?.metadata?.download_url;
                if (!downloadUrl) return;
                const blob = await downloadBlob(downloadUrl);
                if (cancelled) return;
                obj = URL.createObjectURL(blob);
                setPicture({url: obj, opensAlone: OPENS_ALONE.has(blob.type.split(";")[0].trim().toLowerCase())});
            } catch { /* leave it null; caller shows nothing */ }
        })();
        return () => { cancelled = true; if (obj) URL.revokeObjectURL(obj); };
    }, [rn]);
    return picture;
};

const InlineImage = ({ item }: { item: RNFile }) => {
    const picture = useResourceObjectUrl(item.rn);
    if (!picture) return null;
    const image = <img src={picture.url} alt={item.description || item.filename}
                       title={item.filename} loading="lazy"
                       className="rounded max-w-full h-auto border border-gray-200" />;
    return (
        <figure className="my-2">
            {picture.opensAlone ? <a href={picture.url} target="_blank" rel="noreferrer">{image}</a> : image}
            <figcaption className="text-xs text-gray-500 mt-1">{item.filename}</figcaption>
        </figure>
    );
};

export const InlineImageItemsPanel = ({ items }: { items: RNFile[] }) => {
    if (!items || !items.length) return null;
    return (
        <div className="flex flex-col justify-start mt-2">
            {items.map((item, i) => <InlineImage key={item.rn || i} item={item} />)}
        </div>
    );
};
