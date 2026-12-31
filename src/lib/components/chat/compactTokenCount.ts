const compact = new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 2 });

export const compactTokenCount = (count: number | null) =>
	count !== null && count > 10_000 ? compact.format(count) : null;
