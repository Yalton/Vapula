import i18n from "i18next";
import { initReactI18next } from "react-i18next";
import translation from "../openhands/i18n/translation.json";

// Upstream keeps every language in one file keyed by message id then locale.
const en: Record<string, string> = {};
for (const [key, locales] of Object.entries(translation as Record<string, Record<string, string>>)) {
  en[key] = locales.en ?? key;
}
void i18n.use(initReactI18next).init({
  lng: "en",
  // Upstream components call useTranslation("openhands").
  ns: ["openhands"],
  defaultNS: "openhands",
  resources: { en: { openhands: en } },
  interpolation: { escapeValue: false },
});
export default i18n;
export * from "../openhands/i18n/declaration";
