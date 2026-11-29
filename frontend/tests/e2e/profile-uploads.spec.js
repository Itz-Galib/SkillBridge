import { expect, test } from "@playwright/test";

// Synthetic API responses test the browser flow; backend tests exercise real
// image processing, offline extraction, document ownership and persistence.
const photo = {
  name: "photo.png", mimeType: "image/png",
  buffer: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aX1sAAAAASUVORK5CYII=", "base64"),
};
const cv = { name: "resume.txt", mimeType: "text/plain", buffer: Buffer.from("Skills: Python, SQL\nBuilt dashboards.") };

async function openProfile(page, { status = "not_created", failPhoto = false, failCv = false } = {}) {
  const errors = [];
  const calls = [];
  let profileStatus = status;
  let avatar = false;
  let profile = {
    name: "Sadia Rahman", email: "sadia@example.test", summary: "My manual summary.",
    skills: [{ name: "Go", category: "Language" }], education: [], experience: [], projects: [],
    certifications: [], achievements: [], languages: [], references: [], volunteer: [],
    preferences: { job_types: [], locations: [] },
  };
  page.on("pageerror", (error) => errors.push(error.message));
  await page.addInitScript(() => {
    localStorage.setItem("sb_token", "profile-test-token");
    localStorage.setItem("sb_lang", "en");
    // These upload tests do not use proctoring. Avoid downloading/compiling
    // background ML models, which can block the browser on CI/low-end devices.
    window.requestIdleCallback = () => 0;
    window.cancelIdleCallback = () => {};
  });
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname.replace(/^\/api/, "");
    const method = request.method();
    calls.push({ path, method, raw: request.postDataBuffer()?.toString() || "" });
    const ok = (json, status = 200) => route.fulfill({ json, status });
    const meta = { has_avatar: avatar, avatar_updated: avatar ? 123 : null };
    if (path === "/enterprise/me") return ok({ role: "candidate", user: { name: profile.name, email: profile.email } });
    if (path === "/state") return ok({
      user: { name: profile.name, email: profile.email }, consented: true,
      from_profile: profileStatus === "confirmed", has_cv: false, confirmed: [], passports: [], attempts: [], ...meta,
    });
    if (path === "/candidate/profile/status") return ok({ status: profileStatus });
    if (path === "/candidate/profile/draft" && method === "PUT") {
      profileStatus = "draft";
      profile = { ...profile, ...request.postDataJSON() };
      return ok({ ok: true, completeness: { total: 20, sections: {} } });
    }
    if (path === "/candidate/profile/draft" || path === "/candidate/profile") {
      if (method === "PUT") profile = { ...profile, ...request.postDataJSON() };
      return ok({ profile, method: "manual", extraction: { low_confidence_fields: [], missing_fields: [] },
        completeness: { total: 20, sections: {} }, ...meta });
    }
    if (path === "/candidate/profile/confirm") { profileStatus = "confirmed"; return ok({ ok: true }); }
    if (path === "/candidate/avatar" && method === "POST") {
      if (failPhoto) {
        failPhoto = false;
        return ok({ detail: "Could not store the profile photo, please try again" }, 503);
      }
      avatar = true;
      return ok({ ok: true, has_avatar: true, avatar_updated: 123 });
    }
    if (path === "/candidate/avatar" && method === "GET") {
      return route.fulfill({ contentType: photo.mimeType, body: photo.buffer });
    }
    if (path === "/cv/documents") return ok({ documents: [], keep: 3 });
    if (path === "/cv/profile-update") {
      if (failCv) {
        failCv = false;
        return ok({ detail: "Could not store the CV. Please try again." }, 503);
      }
      return ok({ status: "suggestion", method: "cv_offline", document: { id: "new-cv" },
        profile: { summary: "Extracted summary.", headline: "Data analyst", skills: [{ name: "Python", category: "Language" }] },
        extraction: { fields_found: 3, low_confidence_fields: [], missing_fields: [] } });
    }
    return ok({ items: [] });
  });
  await page.goto("/");
  // Unconfirmed candidates are automatically sent to My Profile.
  if (status === "confirmed") await page.getByRole("button", { name: "Edit professional profile" }).click();
  if (status === "not_created") await page.getByRole("button", { name: /Create profile manually/ }).click();
  await expect(page.getByRole("heading", { name: "Upload & extract CV" })).toBeVisible();
  return { errors, calls };
}

test("manual drafts can extract a selected CV without losing edits or publishing", async ({ page }) => {
  const { errors, calls } = await openProfile(page);
  const snapshot = page.locator(".profile-section-card").filter({ has: page.getByRole("heading", { name: /Career Snapshot/ }) });
  await snapshot.getByRole("button", { name: "Edit", exact: true }).click();
  await page.getByLabel("Summary", { exact: true }).fill("Keep my unsaved manual summary.");
  await page.locator(".cv-update-input").setInputFiles(cv);
  await expect(page.getByText(/Read offline in/)).toBeVisible();
  await expect(snapshot.getByRole("textbox", { name: "Summary", exact: true })).toHaveValue("Keep my unsaved manual summary.");
  await expect(snapshot.getByRole("textbox", { name: "Professional headline", exact: true })).toHaveValue("Data analyst");
  const extraction = calls.find((call) => call.path === "/cv/profile-update");
  expect(extraction.raw).toContain('filename="resume.txt"');
  expect(extraction.raw).toContain('name="draft_mode"');
  expect(calls.some((call) => call.path === "/candidate/profile/confirm")).toBe(false);
  await page.getByRole("button", { name: "Save draft", exact: true }).click();
  await expect(page.getByText("Draft saved.", { exact: true })).toBeVisible();
  const saved = JSON.parse(calls.filter((call) => call.path === "/candidate/profile/draft" && call.method === "PUT").at(-1).raw);
  expect(saved.summary).toBe("Keep my unsaved manual summary.");
  expect(saved.document_id).toBe("new-cv");
  expect(saved.method).toBe("cv_offline");
  expect(saved.skills.map((skill) => skill.name)).toContain("Python");
  expect(errors).toEqual([]);
});

test("uploading a photo keeps a manual draft open and preserves it after reload", async ({ page }) => {
  const { errors, calls } = await openProfile(page, { status: "draft" });
  await page.locator(".avatar-file-input").setInputFiles(photo);
  await expect(page.getByRole("button", { name: "Change photo", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Save draft", exact: true })).toBeVisible();
  await expect(page.getByText("Profile photo saved.", { exact: true })).toBeVisible();
  expect(calls.some((call) => call.path === "/candidate/profile/confirm")).toBe(false);
  expect(calls.some((call) => call.path === "/candidate/profile")).toBe(false);
  await page.reload();
  await expect(page.getByRole("heading", { name: "Upload & extract CV" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Change photo", exact: true })).toBeVisible();
  await expect(page.locator(".profile-avatar-image img")).toBeVisible();
  await expect(page.getByRole("button", { name: "Save draft", exact: true })).toBeVisible();
  expect(errors).toEqual([]);
});

test("failed photo uploads clear the preview and allow retrying the same file", async ({ page }) => {
  const { errors } = await openProfile(page, { status: "draft", failPhoto: true });
  await page.locator(".avatar-file-input").setInputFiles(photo);
  await expect(page.getByRole("alert")).toHaveText("Could not store the profile photo, please try again");
  await expect(page.locator(".profile-avatar-image img")).toHaveCount(0);
  await page.locator(".avatar-file-input").setInputFiles(photo);
  await expect(page.getByRole("button", { name: "Change photo", exact: true })).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
  expect(errors).toEqual([]);
});

test("confirmed manual profiles retain CV extraction without the draft flag", async ({ page }) => {
  const { errors, calls } = await openProfile(page, { status: "confirmed" });
  await page.locator(".cv-update-input").setInputFiles(cv);
  await expect(page.getByText(/Read offline in/)).toBeVisible();
  expect(calls.find((call) => call.path === "/cv/profile-update").raw).not.toContain('name="draft_mode"');
  await expect(page.getByRole("button", { name: "Save draft", exact: true })).toHaveCount(0);
  expect(errors).toEqual([]);
});

test("CV extraction failures leave the manual profile editable", async ({ page }) => {
  const { errors } = await openProfile(page, { status: "draft", failCv: true });
  await page.locator(".cv-update-input").setInputFiles(cv);
  await expect(page.getByText("Could not store the CV. Please try again.", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Upload CV", exact: true })).toBeEnabled();
  await expect(page.getByRole("button", { name: "Save draft", exact: true })).toBeEnabled();
  await page.locator(".cv-update-input").setInputFiles(cv);
  await expect(page.getByText(/Read offline in/)).toBeVisible();
  expect(errors).toEqual([]);
});
