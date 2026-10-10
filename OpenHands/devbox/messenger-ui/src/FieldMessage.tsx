/** A refused save's field error: *field* is the dotted path the server named ("" for none). */
export type FieldError = { field: string; message: string };

/** The error's message, shown under the field it names (and nowhere else). */
export function FieldMessage({ error, field, name }: { error: FieldError | null; field: string; name: string }) {
  if (!error || error.field !== field) return null;
  return <p className="mt-1 text-xs text-rose-300" role="alert" data-testid={`error-${name}`}>{error.message}</p>;
}
