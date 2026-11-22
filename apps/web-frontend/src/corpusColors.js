// Series colors and plain names for corpus composition, shared by the admin
// panel and the public homepage so a record type looks and reads the same
// everywhere.

// Register types by export code: a plain name, and a one-line description for
// a tooltip. The codes themselves mean nothing to anyone who hasn't read the
// Open Archieven export documentation.
export const KINDS = {
  bev: ['Population registers', 'Households and residents, as recorded by each municipality'],
  bsg: ['Births', 'Civil birth registers, 1811 onwards'],
  bsh: ['Marriages', 'Civil marriage registers, 1811 onwards'],
  bso: ['Deaths', 'Civil death registers, 1811 onwards'],
  dtb_d: ['Baptisms', 'Church baptism registers, mostly before 1811'],
  dtb_t: ['Church marriages', 'Church marriage registers, mostly before 1811'],
  dtb_b: ['Burials', 'Church burial registers, mostly before 1811'],
  not: ['Notarial deeds', 'Wills, estates and contracts'],
};

export const kindName = (kind) => KINDS[kind]?.[0] || kind;

export const KIND_COLORS = {
  bev: '#10B981',   // Population - Emerald
  bsg: '#3B82F6',   // Births - Blue
  bso: '#6366F1',   // Deaths - Indigo
  not: '#F97316',   // Notarial - Orange
  dtb_d: '#06B6D4', // Baptisms - Cyan
  bsh: '#EC4899',   // Marriages - Pink
  dtb_t: '#F59E0B', // Church Marriages - Amber
  dtb_b: '#8B5CF6', // Burials - Purple
};

/**
 * A distinct HSL color for any archive index, stepping hue by the golden
 * angle (137.508°) so neighbours in the size ranking never look alike.
 */
export function getArchiveColor(index) {
  const hue = (index * 137.508) % 360;
  const saturation = 70 + (index % 3) * 8;
  const lightness = 55 + (index % 4) * 5;
  return `hsl(${hue.toFixed(1)}, ${saturation}%, ${lightness}%)`;
}

export function getKindColor(kind, index) {
  return KIND_COLORS[kind] || getArchiveColor(index + 5);
}
