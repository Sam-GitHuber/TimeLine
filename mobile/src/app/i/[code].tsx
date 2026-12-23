/**
 * `/i/<code>` — somebody's invite link or QR code, opened in the app.
 *
 * It only works out whose link it is and hands over to their profile, where
 * Connect is. **Opening a link never connects anyone**: links get forwarded and
 * QR codes get photographed, so you ask and they approve.
 *
 * Signed out, `useAuthRedirect` holds the link and brings you back here after
 * you log in.
 */

import { useQuery } from '@tanstack/react-query';
import { Redirect, router, useLocalSearchParams } from 'expo-router';
import { ActivityIndicator, Pressable, StyleSheet, Text, View } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';

import { api, ApiError, serverMessage } from '@/api';
import { useAuth } from '@/auth';
import { colors, fontSize, radius, spacing } from '@/theme';

// A render error on this screen stops here instead of blanking the whole app
// (#299). expo-router wraps a route in its `ErrorBoundary` export, and installs
// nothing by default — see `components/ErrorBoundary` for what that means.
export { ErrorBoundary } from '@/components/ErrorBoundary';

export default function InviteScreen() {
  const { code } = useLocalSearchParams<{ code: string }>();
  const { status } = useAuth();
  const query = useQuery({
    queryKey: ['users', 'invite', code],
    queryFn: () => api.getInvite(code),
    // Signed out, this screen is up for a moment before the redirect to login.
    enabled: status === 'signedIn',
  });

  if (query.data) return <Redirect href={`/u/${query.data.id}`} />;

  const goBack = () => {
    if (router.canGoBack()) router.back();
    else router.replace('/');
  };
  const notFound =
    query.error instanceof ApiError && query.error.status === 404;

  return (
    <SafeAreaView style={styles.safe}>
      <Pressable
        onPress={goBack}
        accessibilityRole="button"
        accessibilityLabel="Back"
        hitSlop={8}
        style={styles.backRow}
      >
        <Text style={styles.back}>← Back</Text>
      </Pressable>
      <View style={styles.centre}>
        {notFound ? (
          <>
            <Text style={styles.title}>This link doesn’t work</Text>
            <Text style={styles.body}>
              It may have been reset. Ask them for a new one.
            </Text>
          </>
        ) : query.isError ? (
          <>
            <Text style={styles.title}>Couldn’t open this link</Text>
            <Text style={styles.body}>
              {serverMessage(query.error, 'Check your connection and try again.')}
            </Text>
            <Pressable
              onPress={() => query.refetch()}
              accessibilityRole="button"
              style={styles.retry}
            >
              <Text style={styles.retryText}>Try again</Text>
            </Pressable>
          </>
        ) : (
          <ActivityIndicator color={colors.accent} />
        )}
      </View>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  safe: { flex: 1, backgroundColor: colors.surface },
  backRow: {
    alignSelf: 'flex-start',
    paddingHorizontal: spacing.md,
    paddingBottom: spacing.sm,
  },
  back: { fontSize: fontSize.sm, color: colors.inkFaint, fontWeight: '600' },
  centre: {
    flex: 1,
    alignItems: 'center',
    justifyContent: 'center',
    padding: spacing.xl,
  },
  title: { fontSize: fontSize.base, fontWeight: '700', color: colors.ink },
  body: {
    marginTop: spacing.xs,
    fontSize: fontSize.sm,
    lineHeight: 20,
    color: colors.inkSoft,
    textAlign: 'center',
  },
  retry: {
    marginTop: spacing.md,
    paddingHorizontal: spacing.lg,
    paddingVertical: spacing.sm,
    borderRadius: radius.md,
    borderWidth: 1,
    borderColor: colors.lineStrong,
  },
  retryText: { color: colors.ink, fontWeight: '600' },
});
