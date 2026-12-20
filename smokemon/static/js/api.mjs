// @ts-check
// Every request the dashboard makes to the hub goes through here.

/** GET a JSON endpoint; a non-2xx status throws with the status code as the message. */
export const get = async path => {
  const r = await fetch(path);
  if (!r.ok) throw new Error(String(r.status));
  return r.json();
};
