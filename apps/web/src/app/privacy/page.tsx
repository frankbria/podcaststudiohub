import type { Metadata } from "next"
import Link from "next/link"
import { ContactEmail, LegalPage } from "@/components/legal/LegalPage"
import { LEGAL } from "@/lib/legal"

export const metadata: Metadata = {
  title: `Privacy Policy | ${LEGAL.product}`,
  description: `What ${LEGAL.product} collects, why, who it is shared with, and your choices.`,
}

export default function PrivacyPage() {
  return (
    <LegalPage title="Privacy Policy">
      <p>
        This policy explains what personal information {LEGAL.company}, doing business as {LEGAL.product}{" "}
        (&quot;we&quot;, &quot;us&quot;), collects when you use {LEGAL.site} and the {LEGAL.product} service, what
        we do with it, and the choices you have. It sits alongside our{" "}
        <Link href="/terms" className="text-primary hover:underline">
          Terms of Service
        </Link>
        .
      </p>

      <h2>What we collect</h2>
      <ul>
        <li>
          <strong>Account details:</strong> your email address, your name if you give it, and your password,
          which we store only as a one-way hash.
        </li>
        <li>
          <strong>Your content:</strong> the text, files, web addresses and video links you submit, the text we
          fetch from them, and the scripts, transcripts and audio the Service makes from them.
        </li>
        <li>
          <strong>Billing details:</strong> your plan, minutes used, and the customer, subscription and invoice
          records our payment processor, Stripe, gives us. Stripe collects your card details directly; we never
          see or store your full card number.
        </li>
        <li>
          <strong>Keys and connections you add:</strong> any AI provider API keys you choose to save, which we
          store encrypted, and the access tokens for services you connect, such as Spotify.
        </li>
        <li>
          <strong>Technical data:</strong> IP addresses, browser type and the pages requested, recorded in our
          server logs; and error reports when something breaks.
        </li>
        <li>
          <strong>Usage events:</strong> when you play, download or share an episode in the Service, we record the
          event with your browser or app type, device type, country and a hashed form of your IP address, so we
          can show you your episode statistics. We do not store raw IP addresses for this.
        </li>
      </ul>

      <h2>How we use it</h2>
      <ul>
        <li>to run the Service: generate your scripts and audio, store them, and publish them where you ask;</li>
        <li>to manage your account and plan, take payments, and count your minutes;</li>
        <li>to keep the Service secure, prevent abuse, and fix problems;</li>
        <li>to answer you when you contact us, and to send notices about your account or these policies;</li>
        <li>to meet legal and tax obligations.</li>
      </ul>
      <p>
        We do not sell your personal information, share it for advertising, or use your content to train AI
        models.
      </p>

      <h2>Who we share it with</h2>
      <p>We share personal information only with providers that help us run the Service, and only what each needs:</p>
      <ul>
        <li>
          <strong>AI providers:</strong> OpenAI and Google, to write scripts from your content; OpenAI,
          ElevenLabs and Microsoft, to turn scripts into speech with the voice you choose. They receive the
          content being processed, not your account details, and handle it under their own terms.
        </li>
        <li>
          <strong>Stripe:</strong> to take payments and manage subscriptions.
        </li>
        <li>
          <strong>Hosting and storage:</strong> the servers, storage and error-monitoring services that hold the Service,
          your files and our logs.
        </li>
        <li>
          <strong>Services you connect or publish to:</strong> for example Spotify or podcast directories,
          when you tell us to send your content there.
        </li>
      </ul>
      <p>
        We may also disclose information if the law requires it, to protect people&apos;s safety or our rights,
        or to a buyer if our business is sold, in which case this policy continues to apply to it.
      </p>

      <h2>Cookies</h2>
      <p>
        We use only the cookies needed to keep you signed in and to protect forms. We do not use advertising or
        third-party analytics cookies.
      </p>

      <h2>How long we keep it</h2>
      <p>
        We keep your account and content while your account is open. When you delete your account, we erase its
        records at once, and a background job removes its files and audio from storage shortly after, usually within
        minutes. Copies can remain in our backups for up to 30 days, and in Stripe&apos;s billing records for as long
        as tax and accounting rules require.
        Server logs are kept only as long as we need them to run and secure the Service.
      </p>

      <h2>Your choices and rights</h2>
      <p>
        You can download your audio from the Service at any time, and ask us at{" "}
        <ContactEmail /> to give you a copy of your personal information, correct it, or delete your account.
        Depending on where you live, for example in California or the European Economic Area, you may have further
        rights, such as to object to or limit how we use your information, or to complain to a data protection
        authority. We will answer requests within 30 days and will not treat you differently for making one.
      </p>

      <h2>Security</h2>
      <p>
        We protect your information with encrypted connections, hashed passwords, encrypted API keys, and access
        controls that keep each account&apos;s data separate. No system is perfectly secure, so we cannot promise
        that your information will never be accessed without permission; if a breach affects you, we will tell
        you as the law requires.
      </p>

      <h2>Where it is processed</h2>
      <p>
        We run the Service in the United States, and our providers may process information in other countries.
        Wherever it is processed, we protect it as this policy describes.
      </p>

      <h2>Children</h2>
      <p>
        The Service is not for anyone under {LEGAL.minimumAge}, and we do not knowingly collect information from
        them. If you think a child has given us information, contact us and we will delete it.
      </p>

      <h2>Changes to this policy</h2>
      <p>
        We may update this policy. We will post the new version here with a new date and, for a material change,
        tell you by email or in the Service before it takes effect.
      </p>

      <h2>Contact</h2>
      <p>
        Privacy questions and requests: <ContactEmail />.
      </p>
    </LegalPage>
  )
}
