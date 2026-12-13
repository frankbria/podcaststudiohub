import type { Metadata } from "next"
import Link from "next/link"
import { ContactEmail, LegalPage } from "@/components/legal/LegalPage"
import { LEGAL } from "@/lib/legal"

export const metadata: Metadata = {
  title: `Terms of Service | ${LEGAL.product}`,
  description: `The terms that apply when you use ${LEGAL.product}.`,
}

export default function TermsPage() {
  return (
    <LegalPage title="Terms of Service">
      <p>
        These terms are an agreement between you and {LEGAL.company}, doing business as {LEGAL.product}{" "}
        (&quot;we&quot;, &quot;us&quot;). They apply when you use {LEGAL.site} and the {LEGAL.product} service (the
        &quot;Service&quot;). By creating an account or using the Service you agree to them. If you do not agree,
        do not use the Service.
      </p>

      <h2>1. The Service</h2>
      <p>
        {LEGAL.product} turns material you provide, such as text, documents and web pages, into podcast scripts
        and audio using artificial intelligence. We may add, change or remove features over time.
      </p>

      <h2>2. Who can use it</h2>
      <p>
        You must be at least {LEGAL.minimumAge} years old and able to form a binding contract. If you use the
        Service for an organization, you confirm that you may accept these terms for it, and &quot;you&quot;
        includes that organization.
      </p>

      <h2>3. Your account</h2>
      <p>
        Give us accurate information, keep your password private, and tell us at <ContactEmail /> if you think
        someone else has used your account. You are responsible for what happens under your account.
      </p>

      <h2>4. Plans, minutes and billing</h2>
      <ul>
        <li>
          Plans and prices are listed on the{" "}
          <Link href="/pricing" className="text-primary hover:underline">
            pricing page
          </Link>
          . Each plan includes a number of audio minutes a month. Minutes reset on the 1st of each month and do
          not roll over. A minute made with a premium voice counts as more than one minute, as the pricing page
          shows.
        </li>
        <li>
          Paid plans are billed monthly in advance through our payment processor, Stripe, and renew
          automatically until you cancel. By subscribing you authorize us to charge your payment method each
          month. Prices do not include taxes unless stated.
        </li>
        <li>
          You can cancel at any time from your billing page. Your plan stays active until the end of the period
          you have paid for, and is not renewed after that.
        </li>
        <li>
          Payments are not refunded, including for unused minutes or a partly used month, except where the law
          requires a refund or we decide to give one.
        </li>
        <li>
          If you upgrade during a billing period, you are charged the prorated difference straight away. If a
          payment fails, we may pause or downgrade your plan until it is paid.
        </li>
        <li>
          We may change our prices. A change applies to your next billing period after we tell you about it, and
          you can cancel before it takes effect.
        </li>
      </ul>

      <h2>5. Your content</h2>
      <p>
        You keep ownership of the material you give us (&quot;Inputs&quot;) and, as between you and us, of the
        scripts, transcripts and audio the Service makes for you (&quot;Outputs&quot;). You give us permission to
        store, copy and process your Inputs and Outputs only as needed to run the Service for you, including
        sending them to the AI providers named in our{" "}
        <Link href="/privacy" className="text-primary hover:underline">
          Privacy Policy
        </Link>
        , and to publish them where you tell us to, such as your podcast&apos;s RSS feed.
      </p>
      <p>
        You confirm that you have the rights you need to the Inputs you submit, and that using them with the
        Service does not break anyone else&apos;s rights or any law.
      </p>

      <h2>6. AI-generated output</h2>
      <p>
        Outputs are made by AI models and can be wrong, incomplete or similar to content made for others. Review
        an Output before you publish or rely on it. You are responsible for what you publish. Audio from the
        Service uses synthetic voices; do not present it as the real voice of an identifiable person.
      </p>

      <h2>7. Acceptable use</h2>
      <p>You agree not to use the Service to:</p>
      <ul>
        <li>break the law, or infringe anyone&apos;s copyright, trademark, privacy or other rights;</li>
        <li>impersonate a real person, or mislead listeners about who is speaking;</li>
        <li>make content that is defamatory, harassing, hateful, sexually exploits minors, or promotes violence;</li>
        <li>make spam, scams, or deceptive political content;</li>
        <li>
          get around usage limits or billing, share an account to avoid paying, or access the Service by
          automated means other than features we provide;
        </li>
        <li>probe, overload or attack the Service or its users, or upload malware.</li>
      </ul>
      <p>
        You must also follow the usage policies of the AI providers whose models the Service uses. We may remove
        content or suspend accounts that break these rules.
      </p>

      <h2>8. Other services</h2>
      <p>
        The Service works with services run by others, such as Stripe for payments and podcast directories that
        read your RSS feed. Their own terms apply to your use of them, and we are not responsible for them.
      </p>

      <h2>9. Ending your use</h2>
      <p>
        You can stop using the Service and ask us to delete your account at any time. We may suspend or end your
        access if you break these terms, if we must by law, or if we stop offering the Service; where we can, we
        will tell you first and give you a chance to download your Outputs. Sections 5 (the permission you gave us
        ends once your content is deleted), 6, and 10 to 13 survive the end of this agreement.
      </p>

      <h2>10. Disclaimer</h2>
      <p>
        The Service is provided &quot;as is&quot; and &quot;as available&quot;. To the extent the law allows, we
        make no warranties of any kind, including that the Service will be uninterrupted, error-free, or fit for a
        particular purpose, or that Outputs will be accurate.
      </p>

      <h2>11. Limit of liability</h2>
      <p>
        To the extent the law allows, we are not liable for indirect, incidental, special, consequential or
        punitive damages, or for lost profits, revenue or data. Our total liability for any claim about the
        Service is limited to the amount you paid us in the 12 months before the claim arose, or US$50 if that
        is more.
      </p>

      <h2>12. Indemnity</h2>
      <p>
        You will defend and compensate us for claims and costs brought by others that arise from your Inputs,
        the Outputs you publish, or your breach of these terms.
      </p>

      <h2>13. Governing law</h2>
      <p>
        These terms are governed by the laws of the State of {LEGAL.governingState}, USA, without regard to its
        conflict-of-law rules. Any dispute will be heard in the state or federal courts located in{" "}
        {LEGAL.governingState}, and you and we agree to their jurisdiction. Nothing here takes away rights that
        the consumer law of where you live gives you and that cannot be waived.
      </p>

      <h2>14. Changes to these terms</h2>
      <p>
        We may update these terms. We will post the new version here with a new date and, for a material change,
        tell you by email or in the Service before it takes effect. If you keep using the Service after that, the
        new terms apply.
      </p>

      <h2>15. Contact</h2>
      <p>
        Questions about these terms: <ContactEmail />.
      </p>
    </LegalPage>
  )
}
